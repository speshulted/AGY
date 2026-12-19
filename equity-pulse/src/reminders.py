"""Scheduled position & strategy reminders for Equity Pulse (strictly research-only).

Stores dated reminders in `data/reminders.json`. When a daily scan runs on or after a
reminder's `remind_on` date, `evaluate_due_reminders()` checks whether the symbol is
still held in the latest portfolio snapshot and generates verified, deterministic
corrective-action guidance for the daily brief, HTML dashboard, and mobile/email push.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from src.config import DATA_DIR


def default_reminders_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / "reminders.json"


def load_reminders(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or default_reminders_path()
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("reminders"), list):
            return [r for r in raw["reminders"] if isinstance(r, dict)]
    except Exception:
        return []
    return []


def save_reminders(reminders: list[dict[str, Any]], path: Path | None = None) -> Path:
    p = path or default_reminders_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"reminders": reminders}, indent=2, default=str), encoding="utf-8")
    return p


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48]


def add_reminder(
    *,
    symbol: str | None,
    remind_on: str,
    title: str,
    note: str,
    event_date: str | None = None,
    only_if_held: bool = True,
    reminder_id: str | None = None,
    path: Path | None = None,
    created_on: str | None = None,
) -> dict[str, Any]:
    """Add or update a scheduled reminder in `data/reminders.json`."""
    dt.date.fromisoformat(remind_on)
    if event_date:
        dt.date.fromisoformat(event_date)
    sym = str(symbol).strip().upper() if symbol else None
    rid = reminder_id or _slug(f"{sym or 'general'}-{title}-{remind_on}")
    entry: dict[str, Any] = {
        "id": rid,
        "symbol": sym,
        "remind_on": remind_on,
        "event_date": event_date,
        "title": title.strip(),
        "note": note.strip(),
        "only_if_held": bool(only_if_held) if sym else False,
        "created_on": created_on or dt.date.today().isoformat(),
        "status": "pending",
        "triggered_on": None,
    }
    reminders = load_reminders(path)
    replaced = False
    for idx, existing in enumerate(reminders):
        if existing.get("id") == rid:
            reminders[idx] = entry
            replaced = True
            break
    if not replaced:
        reminders.append(entry)
    reminders.sort(key=lambda r: (str(r.get("remind_on") or ""), str(r.get("id") or "")))
    save_reminders(reminders, path)
    return entry


def _find_position(portfolio_payload: dict[str, Any] | None, symbol: str) -> dict[str, Any] | None:
    if not portfolio_payload:
        return None
    sym = symbol.upper()
    for bucket in ("core_positions", "small_positions"):
        for item in portfolio_payload.get(bucket) or []:
            if str(item.get("symbol") or "").upper() == sym:
                return item
    return None


def _recommend_corrective_action(
    rem: dict[str, Any],
    pos: dict[str, Any] | None,
    as_of: dt.date,
) -> tuple[str, str]:
    """Build verified live status + concrete corrective-action bullets for one due reminder."""
    sym = rem.get("symbol")
    event_str = rem.get("event_date")
    days_to_event: int | None = None
    if event_str:
        try:
            days_to_event = (dt.date.fromisoformat(str(event_str)[:10]) - as_of).days
        except ValueError:
            days_to_event = None

    if not sym:
        status_line = f"Due {rem.get('remind_on')}" + (f" (event {event_str})" if event_str else "")
        action_line = "Review this reminder and adjust open orders or risk limits as needed."
        return status_line, action_line

    if pos is None:
        status_line = f"Not currently held in latest portfolio snapshot (as of {as_of.isoformat()})."
        action_line = "No corrective action required unless you re-entered the position."
        return status_line, action_line

    qty = float(pos.get("qty") or 0.0)
    px = pos.get("live_price") or pos.get("csv_price")
    avg_cost = pos.get("avg_cost")
    gain_usd = pos.get("live_gain_usd") if pos.get("live_gain_usd") is not None else pos.get("csv_gain_usd")
    gain_pct = pos.get("live_gain_pct") if pos.get("live_gain_pct") is not None else pos.get("csv_gain_pct")
    tech = pos.get("technicals") or {}
    sup = tech.get("support_level")
    sup_lbl = tech.get("support_label") or "support"
    res = tech.get("resistance_level")
    res_lbl = tech.get("resistance_label") or "resistance"
    trend = str(tech.get("trend") or "unknown").lower().replace("_", " ")
    open_orders = pos.get("open_orders") or []
    has_downside_stop = any(o.get("is_downside_stop") for o in open_orders)

    qty_str = f"{int(qty)}" if qty.is_integer() else f"{qty:.3f}"
    px_str = f"${float(px):.2f}" if px is not None else "n/a"
    cost_str = f"${float(avg_cost):.2f}" if avg_cost is not None else "n/a"
    pnl_str = (
        f"{'+' if float(gain_usd) >= 0 else '-'}${abs(float(gain_usd)):,.2f} ({float(gain_pct):+.1f}%)"
        if (gain_usd is not None and gain_pct is not None)
        else "n/a"
    )
    event_bits = ""
    if event_str and days_to_event is not None:
        event_bits = f" | Event {event_str} ({days_to_event}d away)"
    status_line = f"Held: {qty_str} shares | Price {px_str} vs Avg Cost {cost_str} | P&L {pnl_str} | Trend: {trend}{event_bits}"

    orders_note = ""
    if open_orders:
        order_desc = ", ".join(
            f"{o.get('action', 'Order')} {o.get('qty')} @ {o.get('price_raw', o.get('order_type', ''))}"
            for o in open_orders[:2]
        )
        orders_note = f" Open orders: {order_desc}."

    sup_str = f"${float(sup):.2f} ({sup_lbl})" if sup is not None else "recent 20-day/50-day support"
    res_str = f"${float(res):.2f} ({res_lbl})" if res is not None else "recent resistance"

    if gain_pct is not None and float(gain_pct) >= 10.0:
        action = (
            f"Lock in gains or trim 50%-100% before event risk; if keeping shares, raise a Stop-Limit order "
            f"(not Stop-Market on thin/HTB names) just below {sup_str} and review any resting sell target near {res_str}.{orders_note}"
        )
    elif gain_pct is not None and float(gain_pct) <= -5.0:
        action = (
            f"Position is underwater ({float(gain_pct):+.1f}%) ahead of event risk; consider cutting or reducing size "
            f"before {event_str or 'the event'} so an adverse gap does not compound losses, and cancel/replace any stale high limit target.{orders_note}"
        )
    else:
        stop_warn = (
            " No active downside stop order is on file." if not has_downside_stop else ""
        )
        action = (
            f"Decide before {event_str or 'the event'} whether to exit flat/small gain or carry through binary risk; "
            f"if holding, protect downside with a Stop-Limit (avoid Stop-Market on thin/HTB shares) below {sup_str} "
            f"and keep a Limit take-profit near {res_str}.{stop_warn}{orders_note}"
        )
    return status_line, action


def format_due_reminders_markdown(evaluated: list[dict[str, Any]]) -> str:
    """Render due reminders into an embeddable Markdown section body (no H1/H2 header)."""
    if not evaluated:
        return ""
    lines: list[str] = []
    for item in evaluated:
        sym = item.get("symbol") or "PORTFOLIO"
        title = item.get("title") or "Scheduled Reminder"
        remind_on = item.get("remind_on") or ""
        lines.append(f"- **{sym} — {title}** (scheduled {remind_on}): {item.get('note')}")
        lines.append(f"  - **Current Status**: {item.get('status_summary')}")
        lines.append(f"  - **Recommended Corrective Action**: {item.get('recommended_action')}")
    lines.append("")
    lines.append("*Research-only reminder. Confirm live quotes and open orders in your brokerage before placing any trade.*")
    return "\n".join(lines)


def evaluate_due_reminders(
    as_of: dt.date,
    *,
    portfolio_payload: dict[str, Any] | None = None,
    path: Path | None = None,
    mark_triggered: bool = True,
    out_md: Path | None = None,
) -> dict[str, Any]:
    """Check `data/reminders.json` for pending reminders on/before `as_of` and produce corrective-action output."""
    reminders_path = path or default_reminders_path()
    reminders = load_reminders(reminders_path)
    as_of_str = as_of.isoformat()

    due_evaluated: list[dict[str, Any]] = []
    closed_not_held: list[str] = []
    changed = False

    for rem in reminders:
        if str(rem.get("status") or "pending") != "pending":
            continue
        remind_on = str(rem.get("remind_on") or "")
        if not remind_on or remind_on > as_of_str:
            continue

        sym = rem.get("symbol")
        pos = _find_position(portfolio_payload, sym) if (sym and portfolio_payload is not None) else None

        if sym and rem.get("only_if_held") and portfolio_payload is not None and pos is None:
            closed_not_held.append(str(rem.get("id") or sym))
            if mark_triggered:
                rem["status"] = "closed_not_held"
                rem["triggered_on"] = as_of_str
                changed = True
            continue

        status_summary, rec_action = _recommend_corrective_action(rem, pos, as_of)
        due_evaluated.append(
            {
                "id": rem.get("id"),
                "symbol": sym,
                "remind_on": remind_on,
                "event_date": rem.get("event_date"),
                "title": rem.get("title"),
                "note": rem.get("note"),
                "held": pos is not None if sym else None,
                "status_summary": status_summary,
                "recommended_action": rec_action,
            }
        )
        if mark_triggered:
            rem["status"] = "triggered"
            rem["triggered_on"] = as_of_str
            changed = True

    if changed and mark_triggered:
        save_reminders(reminders, reminders_path)

    markdown = format_due_reminders_markdown(due_evaluated)
    if out_md and markdown:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(markdown, encoding="utf-8")

    return {
        "as_of": as_of_str,
        "due_count": len(due_evaluated),
        "closed_not_held": closed_not_held,
        "due": due_evaluated,
        "markdown": markdown,
        "reminders_path": str(reminders_path),
    }
