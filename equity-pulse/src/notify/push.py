"""Format daily report and covered-call alerts into mobile digests and send via webhooks/SMTP."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests

from src.config import DATA_DIR, load_env
from src.portfolio import select_actionable_covered_calls


def _format_cc_line(opp: dict[str, Any], *, compact: bool = False) -> str:
    """Format one ADVANTAGEOUS_NOW covered-call alert in plain English (research-only)."""
    sym = str(opp.get("symbol") or "").upper()
    qty = int(opp.get("uncovered_contracts") or 1)
    c = opp.get("target_contract") or {}
    exp = str(c.get("expiration") or opp.get("expiration") or "?")
    dte = c.get("dte") if c.get("dte") is not None else opp.get("dte")
    strike = float(c.get("strike") or 0.0)
    bid = float(c.get("bid") or 0.0)
    ask = float(c.get("ask") or 0.0)
    mid = float(c.get("mid") or 0.0)
    spread = float(c.get("spread_pct") or 0.0)
    oi = int(c.get("open_interest") or 0)
    prem = float(c.get("premium_per_contract_usd") or mid * 100.0)
    ann = float(c.get("annualized_yield_pct") or 0.0)
    eff_exit = float(c.get("effective_exit_price") or (strike + mid))
    otm = float(c.get("otm_pct") or 0.0)

    earn_flag = opp.get("expires_before_earnings")
    earn_tag = (
        "WARNING: earnings inside expiry"
        if earn_flag is False
        else "expires before earnings"
        if earn_flag is True
        else "earnings date unconfirmed"
    )
    cost_flag = c.get("above_avg_cost")
    cost_tag = "above avg cost" if cost_flag is True else ("BELOW avg cost" if cost_flag is False else "")
    order_tag = " | check existing open order first" if opp.get("has_open_orders") else ""

    lot_word = "contract" if qty == 1 else "contracts"
    if compact:
        bits = [
            f"{sym} ({qty} {lot_word}): Sell to Open {exp} ({dte}d) ${strike:.2f} Call",
            f"mid ${mid:.2f} (~${prem:.0f}/lot, {ann:.1f}% ann., {spread:.1f}% spread, OI {oi})",
            earn_tag,
        ]
        if cost_tag:
            bits.append(cost_tag)
        return "- " + " | ".join(bits) + order_tag

    px = opp.get("live_price")
    avg_cost = opp.get("avg_cost")
    px_str = f"${float(px):.2f}" if px is not None else "n/a"
    cost_str = f"${float(avg_cost):.2f}" if avg_cost is not None else "n/a"
    return (
        f"- **{sym}** ({qty} uncovered {lot_word} | Price {px_str} vs Avg Cost {cost_str})\n"
        f"  - Contract: {exp} ({dte} DTE) ${strike:.2f} Call (+{otm:.1f}% OTM, {cost_tag or 'cost n/a'})\n"
        f"  - Live Quotes: Bid ${bid:.2f} / Ask ${ask:.2f} / Mid ${mid:.2f} (~${prem:.0f} per contract, "
        f"{ann:.1f}% annualized, {spread:.1f}% spread, OI {oi})\n"
        f"  - Exit & Timing: Effective exit ${eff_exit:.2f} if called away | {earn_tag}{order_tag}\n"
        f"  - Schwab Blueprint (Research-Only): Trade -> Options -> {sym} -> Sell to Open {qty}x "
        f"{exp} ${strike:.2f} Call -> Limit near ${mid:.2f} (Day order; never Market)."
    )


def format_covered_call_alerts(
    opportunities: list[dict[str, Any]],
    *,
    as_of: str | None = None,
    compact: bool = False,
) -> str:
    """Format actionable covered-call timing alerts for mobile push or email."""
    if not opportunities:
        return ""
    header = f"# Equity Pulse Covered Call Alert — {as_of}" if as_of else "# Equity Pulse Covered Call Alert"
    lines = [_format_cc_line(opp, compact=compact) for opp in opportunities]
    footer = (
        "Research-only alert. Verify live quotes during regular hours (9:30 AM-4:00 PM ET) and use Limit orders only."
    )
    if compact:
        return "\n".join([f"**Covered Call Alert ({as_of or 'Live'})**", *lines, footer])
    return "\n\n".join([header, "\n".join(lines), f"*{footer}*"])


def format_mobile_digest(
    report_text: str,
    max_chars: int = 1800,
    covered_calls: list[dict[str, Any]] | None = None,
) -> str:
    """Extract title, plain-English summary, regime, card takeaways, and ready covered calls into a mobile digest."""
    lines = report_text.splitlines()
    title = next((ln for ln in lines if ln.startswith("# ")), "# Equity Pulse Daily Digest")
    summary_lines = [ln for ln in lines if re.match(r"^- \*\*(Market Mood|Prior-Day Accuracy|Dual-Strategy|Macro|Regime|Scorecard)", ln)]

    card_entries: list[str] = []
    for idx, ln in enumerate(lines):
        if ln.startswith("### ["):
            headline = ln.replace("### ", "")
            plain = ""
            for nxt in lines[idx + 1 : idx + 6]:
                if nxt.startswith("### ["):
                    break
                if "**Plain-English Takeaway**:" in nxt:
                    plain = nxt.split("**Plain-English Takeaway**:", 1)[1].strip()
                    break
            card_entries.append(f"- **{headline}**" + (f" — {plain}" if plain else ""))

    parts = [title]
    if summary_lines:
        parts.append("\n".join(summary_lines[:4]))
    if card_entries:
        parts.append("**Top Setups:**\n" + "\n".join(card_entries[:10]))
    else:
        parts.append("No setups passed all screening & risk-critic gates today.")

    if covered_calls:
        cc_lines = [_format_cc_line(opp, compact=True) for opp in covered_calls[:5]]
        parts.append("**Covered Call Alerts (Ready Now):**\n" + "\n".join(cc_lines))

    port_m = re.search(r"^##\s+Portfolio Action Plan\s*\n(.*?)(?=^##\s|\Z)", report_text, re.MULTILINE | re.DOTALL)
    if port_m:
        p_lines = [ln.strip() for ln in port_m.group(1).splitlines() if re.match(r"^(?:[-*]|\d+\.)\s+", ln.strip())]
        if p_lines:
            parts.append("**Portfolio Priority Actions:**\n" + "\n".join(p_lines[:3]))

    rem_m = re.search(r"^##\s+Scheduled Reminders\s*\n(.*?)(?=^##\s|\Z)", report_text, re.MULTILINE | re.DOTALL)
    if rem_m:
        r_lines = [ln.strip() for ln in rem_m.group(1).splitlines() if ln.strip().startswith("- ")]
        if r_lines:
            parts.append("**Scheduled Reminders (Due Today):**\n" + "\n".join(r_lines[:4]))

    assess_m = re.search(r"^##\s+Performance Assessment\s*\n(.*?)(?=^##\s|\Z)", report_text, re.MULTILINE | re.DOTALL)
    if assess_m:
        a_lines = [ln.strip() for ln in assess_m.group(1).splitlines() if ln.strip().startswith("- ")]
        if a_lines:
            parts.append("**Milestone Assessment:**\n" + "\n".join(a_lines[:2]))

    digest = "\n\n".join(parts)
    if len(digest) > max_chars:
        digest = digest[: max_chars - 3] + "..."
    return digest


def _redact(text: str, secrets: list[str]) -> str:
    """Remove bot tokens and webhook URLs from text that may be printed (fork Part B bug 7: the Telegram URL embeds
    the token, and requests puts the URL in its error message)."""
    for s in secrets:
        text = text.replace(s, "***")
    return re.sub(r"/bot[0-9]+:[A-Za-z0-9_-]+", "/bot***", text)


def _split_discord_chunks(text: str, limit: int = 1950) -> list[str]:
    """Split long text cleanly on line boundaries to fit Discord's 2,000-character message cap."""
    s = (text or "").strip()
    if not s:
        return []
    if len(s) <= limit:
        return [s]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in s.splitlines():
        add = len(line) + (1 if cur else 0)
        if cur and cur_len + add > limit:
            chunks.append("\n".join(cur))
            cur = [line[:limit]]
            cur_len = len(cur[0])
        else:
            cur.append(line[:limit])
            cur_len += add
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _dispatch_channels(
    digest: str,
    *,
    email_subject: str,
    email_body: str,
    dry_run: bool = False,
    timeout: float = 10.0,
    attachments: list[Path] | None = None,
) -> dict[str, Any]:
    """Send digest to Discord/Slack/Telegram (with optional Discord file attachments) and full text to SMTP."""
    load_env()
    valid_files = [Path(p) for p in (attachments or []) if p and Path(p).exists() and Path(p).is_file()]
    if dry_run:
        return {
            "dry_run": True,
            "sent": [],
            "digest": digest,
            "email_subject": email_subject,
            "email_body": email_body,
            "attachments": [p.name for p in valid_files],
        }

    sent: list[str] = []
    errors: list[str] = []
    secrets = [
        s
        for s in (
            os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            os.getenv("SLACK_WEBHOOK_URL", "").strip(),
            os.getenv("SMTP_PASSWORD", "").strip(),
            os.getenv("SMTP_PASS", "").strip(),
        )
        if s
    ]

    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        try:
            chunks = _split_discord_chunks(digest, limit=1950) or ["Equity Pulse update"]
            for idx, chunk in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                if is_last and valid_files:
                    handles = []
                    try:
                        files_payload = {}
                        for f_i, fp in enumerate(valid_files[:4]):
                            fh = fp.open("rb")
                            handles.append(fh)
                            files_payload[f"files[{f_i}]"] = (fp.name, fh)
                        r = requests.post(
                            discord_url,
                            data={"payload_json": json.dumps({"content": chunk})},
                            files=files_payload,
                            timeout=max(timeout, 20.0),
                        )
                        r.raise_for_status()
                    finally:
                        for fh in handles:
                            fh.close()
                else:
                    r = requests.post(discord_url, json={"content": chunk}, timeout=timeout)
                    r.raise_for_status()
            sent.append("discord")
        except Exception as exc:
            errors.append(f"discord: {_redact(str(exc), secrets)}")

    slack_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if slack_url:
        try:
            r = requests.post(slack_url, json={"text": digest}, timeout=timeout)
            r.raise_for_status()
            sent.append("slack")
        except Exception as exc:
            errors.append(f"slack: {_redact(str(exc), secrets)}")

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        try:
            url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            r = requests.post(url, json={"chat_id": tg_chat, "text": digest}, timeout=timeout)
            r.raise_for_status()
            sent.append("telegram")
        except Exception as exc:
            errors.append(f"telegram: {_redact(str(exc), secrets)}")

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_to = os.getenv("SMTP_TO", "").strip()
    if smtp_host and smtp_to:
        try:
            msg = EmailMessage()
            msg["Subject"] = email_subject
            msg["From"] = os.getenv("SMTP_FROM", os.getenv("SMTP_USER", "equity-pulse@localhost"))
            msg["To"] = smtp_to
            msg.set_content(email_body)
            port = int(os.getenv("SMTP_PORT", "587"))
            with smtplib.SMTP(smtp_host, port, timeout=timeout) as server:
                server.starttls()
                user = os.getenv("SMTP_USER", "").strip()
                pwd = os.getenv("SMTP_PASS", "").strip()
                if user and pwd:
                    server.login(user, pwd)
                server.send_message(msg)
            sent.append("smtp")
        except Exception as exc:
            errors.append(f"smtp: {_redact(str(exc), secrets)}")

    return {"dry_run": False, "sent": sent, "errors": errors, "digest": digest}


def send_notifications(
    report_path: Path,
    dry_run: bool = False,
    timeout: float = 10.0,
    portfolio_path: Path | None = None,
) -> dict[str, Any]:
    """Dispatch mobile digest to any configured Discord, Slack, Telegram, or SMTP channel."""
    text = Path(report_path).read_text(encoding="utf-8")
    ready_cc: list[dict[str, Any]] = []
    if portfolio_path is not None and Path(portfolio_path).exists():
        try:
            port_payload = json.loads(Path(portfolio_path).read_text(encoding="utf-8"))
            ready_cc = select_actionable_covered_calls(port_payload)
        except Exception:
            ready_cc = []

    digest = format_mobile_digest(text, covered_calls=ready_cc or None)
    stem = Path(report_path).stem
    subject = f"Equity Pulse Daily Research Brief — {stem}"
    has_reminders = "## Scheduled Reminders" in text
    if has_reminders:
        subject = f"{subject} [Reminder Due]"
    email_body = text
    if ready_cc:
        syms = ", ".join(str(x.get("symbol") or "") for x in ready_cc)
        subject = f"{subject} ({len(ready_cc)} Covered Call Alert{'s' if len(ready_cc) != 1 else ''}: {syms})"
        alert_block = format_covered_call_alerts(ready_cc, as_of=stem, compact=False)
        email_body = f"{alert_block}\n\n---\n\n{text}"

    attachments: list[Path] = [Path(report_path)]
    html_peer = Path(report_path).with_suffix(".html")
    if html_peer.exists():
        attachments.append(html_peer)

    res = _dispatch_channels(
        digest,
        email_subject=subject,
        email_body=email_body,
        dry_run=dry_run,
        timeout=timeout,
        attachments=attachments,
    )
    res["covered_call_alerts"] = len(ready_cc)
    if ready_cc:
        res["covered_call_symbols"] = [str(x.get("symbol") or "") for x in ready_cc]
    return res


def _alert_key(date_key: str, opp: dict[str, Any]) -> str:
    c = opp.get("target_contract") or {}
    sym = str(opp.get("symbol") or "").upper()
    exp = str(c.get("expiration") or opp.get("expiration") or "")
    strike = float(c.get("strike") or 0.0)
    return f"{date_key}|{sym}|{exp}|{strike:.2f}"


def _load_alert_state(state_path: Path) -> dict[str, str]:
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        sent_map = raw.get("sent") if isinstance(raw, dict) else {}
        return {str(k): str(v) for k, v in sent_map.items()} if isinstance(sent_map, dict) else {}
    except Exception:
        return {}


def _save_alert_state(state_path: Path, sent_map: dict[str, str], today: dt.date) -> None:
    cutoff = (today - dt.timedelta(days=14)).isoformat()
    pruned = {k: v for k, v in sent_map.items() if v >= cutoff}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"sent": pruned}, indent=2, sort_keys=True), encoding="utf-8")


def send_covered_call_alerts(
    portfolio_payload: dict[str, Any],
    *,
    as_of: str | None = None,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    require_pre_earnings: bool = False,
    require_above_cost: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Notify configured channels when covered-call timing turns ADVANTAGEOUS_NOW (deduplicated daily)."""
    date_key = as_of or str(portfolio_payload.get("run_date") or dt.date.today().isoformat())
    try:
        today = dt.date.fromisoformat(date_key[:10])
    except ValueError:
        today = dt.date.today()
        date_key = today.isoformat()

    ready = select_actionable_covered_calls(
        portfolio_payload,
        require_pre_earnings=require_pre_earnings,
        require_above_cost=require_above_cost,
    )
    st_path = state_path or (DATA_DIR / "covered_call_alerts_state.json")
    prior = _load_alert_state(st_path)

    if force:
        new_alerts = list(ready)
    else:
        new_alerts = [opp for opp in ready if _alert_key(date_key, opp) not in prior]

    if not new_alerts:
        return {
            "dry_run": dry_run,
            "date": date_key,
            "ready_count": len(ready),
            "new_alert_count": 0,
            "symbols": [],
            "sent": [],
            "errors": [],
            "skipped_reason": "no_ready_opportunities" if not ready else "already_notified_today",
        }

    digest = format_covered_call_alerts(new_alerts, as_of=date_key, compact=True)
    if len(digest) > 1800:
        digest = digest[:1797] + "..."
    email_body = format_covered_call_alerts(new_alerts, as_of=date_key, compact=False)
    syms = [str(opp.get("symbol") or "").upper() for opp in new_alerts]
    subject = f"Equity Pulse Covered Call Alert — {date_key} ({', '.join(syms)})"

    out = _dispatch_channels(digest, email_subject=subject, email_body=email_body, dry_run=dry_run, timeout=timeout)
    out.update(
        {
            "date": date_key,
            "ready_count": len(ready),
            "new_alert_count": len(new_alerts),
            "symbols": syms,
        }
    )

    if not dry_run and out.get("sent"):
        for opp in new_alerts:
            prior[_alert_key(date_key, opp)] = date_key
        _save_alert_state(st_path, prior, today)
    return out
