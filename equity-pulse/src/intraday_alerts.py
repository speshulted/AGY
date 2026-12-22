"""Intraday Entry-Zone, Stop, and Target alert evaluator powered by live Schwab quotes.

Strictly research-only: compares today's validated Equity Pulse setups against live Schwab quotes
and dispatches deduplicated mobile/email notifications when a setup enters its Entry Zone,
breaches its Stop Price, or reaches its Target Price. Never places or routes orders.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from src.config import DATA_DIR, REPORTS_DIR, UniverseConfig, load_universe_config
from src.notify.push import _dispatch_channels, _load_alert_state, _save_alert_state
from src.tos_export import extract_tos_data


def _extract_live_price(quote_obj: dict[str, Any] | None) -> tuple[float | None, float | None, float | None]:
    if not isinstance(quote_obj, dict):
        return None, None, None
    q = quote_obj.get("quote") if isinstance(quote_obj.get("quote"), dict) else quote_obj
    for k in ("lastPrice", "mark", "regularMarketLastPrice", "closePrice"):
        val = q.get(k)
        if val is not None:
            try:
                px = float(val)
                if px > 0:
                    bid = float(q["bidPrice"]) if q.get("bidPrice") is not None else None
                    ask = float(q["askPrice"]) if q.get("askPrice") is not None else None
                    return px, bid, ask
            except (TypeError, ValueError):
                continue
    return None, None, None


def evaluate_intraday_setups(
    setups: list[dict[str, Any]],
    live_quotes: dict[str, Any],
) -> list[dict[str, Any]]:
    """Classify each surviving setup against live quotes: IN_ENTRY_ZONE, STOP_BREACHED, or TARGET_REACHED."""
    triggered: list[dict[str, Any]] = []
    for s in setups:
        sym = str(s["ticker"]).upper()
        px, bid, ask = _extract_live_price(live_quotes.get(sym))
        if px is None:
            continue
        direction = str(s["direction"]).upper()
        e_lo = float(s["entry_low"])
        e_hi = float(s["entry_high"])
        stop_p = float(s["stop_price"])
        tgt_p = float(s["target_price"])

        event: str | None = None
        if direction == "LONG":
            if px <= stop_p:
                event = "STOP_BREACHED"
            elif px >= tgt_p:
                event = "TARGET_REACHED"
            elif e_lo <= px <= e_hi:
                event = "IN_ENTRY_ZONE"
        else:
            if px >= stop_p:
                event = "STOP_BREACHED"
            elif px <= tgt_p:
                event = "TARGET_REACHED"
            elif e_lo <= px <= e_hi:
                event = "IN_ENTRY_ZONE"

        if event is not None:
            triggered.append(
                {
                    "ticker": sym,
                    "direction": direction,
                    "bucket": int(s["bucket"]),
                    "horizon": s.get("horizon", ""),
                    "event": event,
                    "live_price": round(px, 2),
                    "bid": round(bid, 2) if bid is not None else None,
                    "ask": round(ask, 2) if ask is not None else None,
                    "entry_low": e_lo,
                    "entry_high": e_hi,
                    "stop_price": stop_p,
                    "target_price": tgt_p,
                    "reward_risk_ratio": float(s["reward_risk_ratio"]),
                }
            )
    return triggered


def format_intraday_alerts(alerts: list[dict[str, Any]], *, as_of: str) -> str:
    """Format triggered intraday setup alerts in plain English (research-only)."""
    if not alerts:
        return ""
    lines = [f"**Equity Pulse Intraday Alert — {as_of}**"]
    for a in alerts:
        label = a["event"].replace("_", " ")
        ba = f" (Bid ${a['bid']:.2f} / Ask ${a['ask']:.2f})" if a.get("bid") and a.get("ask") else ""
        lines.append(
            f"- **{a['ticker']} [{a['direction']} B{a['bucket']}] — {label}**: "
            f"Live ${a['live_price']:.2f}{ba} | Entry ${a['entry_low']:.2f}-${a['entry_high']:.2f} | "
            f"Stop ${a['stop_price']:.2f} | Target ${a['target_price']:.2f} (R:R {a['reward_risk_ratio']:.2f})"
        )
    lines.append("Research-only alert. Verify live quotes and use Limit orders only.")
    return "\n".join(lines)


def run_intraday_alert_check(
    report_path: Path,
    candidates_path: Path | None,
    live_quotes: dict[str, Any],
    *,
    as_of: str | None = None,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    cfg: UniverseConfig | None = None,
) -> dict[str, Any]:
    """Evaluate surviving setups against live quotes and send deduplicated notifications."""
    rep_path = Path(report_path)
    report_text = rep_path.read_text(encoding="utf-8") if rep_path.exists() else ""
    cand_payload = (
        json.loads(Path(candidates_path).read_text(encoding="utf-8"))
        if candidates_path and Path(candidates_path).exists()
        else None
    )
    data = extract_tos_data(report_text, cand_payload, None, cfg=cfg or load_universe_config())
    setups = data["setups"]
    date_key = as_of or data["run_date"] or dt.date.today().isoformat()
    try:
        today = dt.date.fromisoformat(date_key[:10])
    except ValueError:
        today = dt.date.today()
        date_key = today.isoformat()

    triggered = evaluate_intraday_setups(setups, live_quotes)
    st_path = state_path or (DATA_DIR / "intraday_alerts_state.json")
    prior = _load_alert_state(st_path)

    def _key(a: dict[str, Any]) -> str:
        return f"{date_key}|{a['ticker']}|{a['event']}"

    new_alerts = list(triggered) if force else [a for a in triggered if _key(a) not in prior]
    if not new_alerts:
        return {
            "ok": True,
            "date": date_key,
            "setups_monitored": len(setups),
            "triggered_count": len(triggered),
            "new_alert_count": 0,
            "alerts": triggered,
            "sent": [],
            "errors": [],
            "skipped_reason": "no_triggers" if not triggered else "already_notified_today",
        }

    body = format_intraday_alerts(new_alerts, as_of=date_key)
    syms = ", ".join(f"{a['ticker']} ({a['event'].replace('_', ' ')})" for a in new_alerts[:5])
    subject = f"Equity Pulse Intraday Alert — {date_key}: {syms}"
    dispatch = _dispatch_channels(body, email_subject=subject, email_body=body, dry_run=dry_run)

    if not dry_run and dispatch.get("sent"):
        for a in new_alerts:
            prior[_key(a)] = date_key
        _save_alert_state(st_path, prior, today)

    return {
        "ok": True,
        "date": date_key,
        "setups_monitored": len(setups),
        "triggered_count": len(triggered),
        "new_alert_count": len(new_alerts),
        "alerts": new_alerts,
        **dispatch,
    }


def latest_report_paths(reports_dir: Path = REPORTS_DIR, data_dir: Path = DATA_DIR) -> tuple[Path | None, Path | None]:
    """Locate the newest dated report Markdown and matching candidates JSON."""
    reps = sorted(Path(reports_dir).glob("????-??-??.md"), reverse=True)
    if not reps:
        return None, None
    rep = reps[0]
    cand = Path(data_dir) / f"candidates_{rep.stem}.json"
    return rep, (cand if cand.exists() else None)
