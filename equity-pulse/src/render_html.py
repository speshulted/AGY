"""Self-contained graphic HTML web dashboard generator for Equity Pulse daily reports."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from src.config import REPORTS_DIR
from src.ingest.options_flow import options_unavailable_text
from src.validate import CARD_HEADER_RE, PRICE_LINE_RE, level_lines


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _fmt_mcap(mcap: float | None) -> str:
    if mcap is None:
        return "N/A"
    v = float(mcap)
    if v >= 1e12:
        return f"${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    return f"${v:,.0f}"


def _summary_html(report_text: str) -> str:
    """The report's `## Plain-English Summary` section as short paragraphs (markdown marks stripped)."""
    m = re.search(r"^##\s+Plain-English Summary\s*\n(.*?)(?=^#{2,3}\s|\Z)", report_text, re.MULTILINE | re.DOTALL)
    if not m:
        return ""
    lines = [re.sub(r"^\s*[-*]\s+", "", ln).replace("**", "").replace("`", "").strip() for ln in m.group(1).splitlines()]
    paras = [ln for ln in lines if ln and ln != "---"]
    if not paras:
        return ""
    body = "".join(f"<p>{_esc(p)}</p>" for p in paras[:12])
    return f'<section class="panel summary"><h2>Summary</h2>{body}</section>'


_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _extract_bullet(block: str, label: str) -> str:
    """A card bullet's text with its indented sub-bullets, one item per line, markdown marks stripped
    (links kept as [text](url) for _rich to turn into anchors)."""
    m = re.search(rf"^-\s+\*\*{re.escape(label)}\*\*:[ \t]*(.*)$", block, re.MULTILINE)
    if not m:
        return ""
    items = [m.group(1).strip()]
    for ln in block[m.end():].splitlines()[1:]:
        if not ln.strip():
            break
        if not ln.startswith((" ", "\t")):
            break
        items.append(ln.strip())
    out = []
    for it in items:
        it = re.sub(r"^[-*]\s+", "", it).replace("**", "").replace("`", "").strip()
        if it:
            out.append(it)
    return "\n".join(out)


def _rich(text: Any) -> str:
    """Escape a bullet's text for HTML: one line per item, [text](url) as a link."""
    parts: list[str] = []
    pos = 0
    s = str(text or "")
    for m in _LINK_RE.finditer(s):
        parts.append(_esc(s[pos:m.start()]))
        parts.append(f'<a href="{_esc(m.group(2))}" target="_blank" rel="noopener">{_esc(m.group(1))}</a>')
        pos = m.end()
    parts.append(_esc(s[pos:]))
    return "".join(parts).replace("\n", "<br>")


def _parse_cards_from_report(
    report_text: str,
    candidates_payload: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Extract structured cards from reports/YYYY-MM-DD.md enriched with candidates JSON metadata."""
    # Keyed by bucket too: one ticker can sit in two buckets with different levels, options expiry and blueprint.
    cand_lookup: dict[tuple[str, str, int], dict[str, Any]] = {}
    if candidates_payload:
        for b_num, bkey in ((1, "bucket_1"), (2, "bucket_2"), (3, "bucket_3"), (4, "bucket_4")):
            for item in candidates_payload.get("buckets", {}).get(bkey, []):
                cand_lookup[(str(item["ticker"]).upper(), str(item["direction"]).upper(), b_num)] = item

    cards: list[dict[str, Any]] = []
    matches = list(CARD_HEADER_RE.finditer(report_text))
    for i, m in enumerate(matches):
        direction = m.group(1).upper()
        ticker = m.group(2).upper()
        bucket = int(m.group(3))
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(report_text)
        block = report_text[start:end]

        truth = cand_lookup.get((ticker, direction, bucket), {})

        levels = level_lines(block)  # never a price quoted in the prose

        def _num(key: str, fallback: Any = None) -> float | None:
            hit = PRICE_LINE_RE[key].search(levels)
            if hit:
                return float(hit.group(1).replace(",", ""))
            val = truth.get(key)
            return float(val) if val is not None else fallback

        ref_p = _num("ref_price", 0.0) or 0.0
        entry_lo = _num("entry_low", ref_p) or ref_p
        entry_hi = _num("entry_high", entry_lo) or entry_lo
        stop_p = _num("stop_price", ref_p) or ref_p
        target_p = _num("target_price", ref_p) or ref_p
        rvol = _num("rvol_20d", truth.get("rvol_20d"))

        entry_mid = (entry_lo + entry_hi) / 2.0
        if direction == "LONG":
            rr = (target_p - entry_mid) / max(entry_mid - stop_p, 0.01)
        else:
            rr = (entry_mid - target_p) / max(stop_p - entry_mid, 0.01)

        horizon_m = re.search(r"Bucket\s+[1234]\s*\(([^)]+)\)", block)
        horizon = horizon_m.group(1) if horizon_m else truth.get("horizon", "")

        plain = _extract_bullet(block, "Plain-English Takeaway")
        drivers = _extract_bullet(block, "Deterministic Drivers") or "; ".join(truth.get("reasons", []))
        thesis = _extract_bullet(block, "Forensic Thesis")
        catalyst_check = _extract_bullet(block, "Catalyst Check")
        risk_flags = _extract_bullet(block, "Risk Flags") or "; ".join(truth.get("warnings", []))
        counter = (
            _extract_bullet(block, "How this fails (Invalidation)")
            if direction == "LONG"
            else _extract_bullet(block, "Squeeze / Upside Hazard")
        )

        cards.append(
            {
                "ticker": ticker,
                "direction": direction,
                "bucket": bucket,
                "horizon": horizon,
                "strategy_style": truth.get("strategy_style")
                or ("Investing (Long)" if direction == "LONG" else "Forensic / Tactical Short"),
                "score": truth.get("score"),  # missing stays missing (the chart prints n/a), never a made-up 75
                "market_cap": truth.get("market_cap"),
                "ref_price": ref_p,
                "entry_low": entry_lo,
                "entry_high": entry_hi,
                "stop_price": stop_p,
                "target_price": target_p,
                "reward_risk_ratio": round(rr, 2),
                "rvol_20d": rvol,
                "plain_english": plain,
                "drivers": drivers,
                "thesis": thesis,
                "catalyst_check": catalyst_check,
                "risk_flags": risk_flags,
                "counter_thesis": counter,
                "options_flow": truth.get("options_flow") or {},
                "options_playbook": truth.get("options_playbook") or {},
                "portfolio_guard": truth.get("portfolio_guard") or {},
                "lazy_prices": truth.get("lazy_prices") or {},
                "ats_footprint": truth.get("ats_footprint") or {},
                "options_text": _extract_bullet(block, "Options Flow & Chain"),
                "conviction": _extract_bullet(block, "Conviction"),
                "review": _extract_bullet(block, "Review"),
                "industry_check": _extract_bullet(block, "Industry Check"),
                "sources": _extract_bullet(block, "Sources"),
                "number_check": _extract_bullet(block, "Number Check"),
                # The screen's own reasons, verbatim from the JSON: every driver keeps its number (review item 8)
                "screen_reasons": [str(r) for r in (truth.get("reasons") or [])],
                "levels_basis": truth.get("levels_basis"),
                "sec_urls": truth.get("sec_urls", []),
                "company_name": truth.get("company_name"),
                "sector": truth.get("sector"),
                "industry": truth.get("industry"),
                "sector_etf": truth.get("sector_etf"),
                "rel_perf": truth.get("rel_perf"),
            }
        )
    return cards


def _levels_line(card: dict[str, Any]) -> str:
    """One muted line under the price ladder: stop and target distances and the chart levels in the way. Days whose
    candidates JSON has no `levels_basis` print nothing."""
    basis = card.get("levels_basis")
    return f'<p class="muted levels-basis">{_esc(str(basis))}</p>' if basis else ""


def _svg_price_ladder(card: dict[str, Any]) -> str:
    """Render an inline SVG visual Risk/Reward price ladder showing Stop, Entry, Ref, and Target."""
    direction = card["direction"]
    ref_p = card["ref_price"]
    stop_p = card["stop_price"]
    target_p = card["target_price"]
    lo = min(ref_p, stop_p, target_p, card["entry_low"])
    hi = max(ref_p, stop_p, target_p, card["entry_high"])
    span = max(hi - lo, 0.01)
    pad = span * 0.08
    min_v = lo - pad
    max_v = hi + pad
    rng = max(max_v - min_v, 0.01)

    def x_pos(price: float) -> float:
        return round(24.0 + ((price - min_v) / rng) * 352.0, 1)

    x_stop = x_pos(stop_p)
    x_ref = x_pos(ref_p)
    x_tgt = x_pos(target_p)

    risk_x1, risk_x2 = sorted([x_stop, x_ref])
    rew_x1, rew_x2 = sorted([x_ref, x_tgt])
    rew_color = "#10b981" if direction == "LONG" else "#f43f5e"
    risk_color = "#64748b"

    return (
        '<svg class="ladder-svg" viewBox="0 0 400 72" role="img" aria-label="Price Risk Reward Ladder">'
        '<line x1="24" y1="36" x2="376" y2="36" stroke="#334155" stroke-width="6" stroke-linecap="round"/>'
        f'<line x1="{risk_x1}" y1="36" x2="{risk_x2}" y2="36" stroke="{risk_color}" stroke-width="8" stroke-linecap="round"/>'
        f'<line x1="{rew_x1}" y1="36" x2="{rew_x2}" y2="36" stroke="{rew_color}" stroke-width="8" stroke-linecap="round"/>'
        f'<circle cx="{x_stop}" cy="36" r="6" fill="#ef4444" stroke="#0f172a" stroke-width="2"/>'
        f'<circle cx="{x_ref}" cy="36" r="6" fill="#f8fafc" stroke="#0f172a" stroke-width="2"/>'
        f'<circle cx="{x_tgt}" cy="36" r="6" fill="#10b981" stroke="#0f172a" stroke-width="2"/>'
        f'<text x="{x_stop}" y="18" text-anchor="middle" fill="#fca5a5" font-size="10" font-weight="600">Stop ${stop_p:.2f}</text>'
        f'<text x="{x_ref}" y="62" text-anchor="middle" fill="#e2e8f0" font-size="10" font-weight="700">Ref ${ref_p:.2f}</text>'
        f'<text x="{x_tgt}" y="18" text-anchor="middle" fill="#6ee7b7" font-size="10" font-weight="600">Target ${target_p:.2f}</text>'
        "</svg>"
    )


def _svg_score_chart(cards: list[dict[str, Any]]) -> str:
    """Render an inline SVG horizontal bar chart comparing setup scores across Investing & Shorts."""
    if not cards:
        return ""
    row_h = 30
    height = max(60, 24 + len(cards) * row_h)
    bars: list[str] = []
    for idx, c in enumerate(cards):  # every card: the height above is sized for all of them
        y = 14 + idx * row_h
        raw = c.get("score")
        score = max(0.0, min(100.0, float(raw))) if raw is not None else None  # a missing score is never drawn as 70
        bar_w = round((score / 100.0) * 260.0, 1) if score is not None else 0.0
        color = "#10b981" if c["direction"] == "LONG" else "#f43f5e"
        label = f"{c['ticker']} ({c['direction']})"
        shown = f"{score:.0f}" if score is not None else "n/a"
        bars.append(
            f'<text x="6" y="{y + 15}" fill="#cbd5e1" font-size="11" font-weight="600">{_esc(label)}</text>'
            f'<rect x="118" y="{y + 3}" width="260" height="16" rx="4" fill="#1e293b"/>'
            f'<rect x="118" y="{y + 3}" width="{bar_w}" height="16" rx="4" fill="{color}"/>'
            f'<text x="386" y="{y + 15}" fill="#f8fafc" font-size="11" font-weight="600">{shown}</text>'
        )
    return (
        f'<svg class="chart-svg" viewBox="0 0 420 {height}" role="img" aria-label="Candidate Score Comparison">'
        + "".join(bars)
        + "</svg>"
    )


def _ret_pct(v: Any) -> str | None:
    return f"{float(v) * 100:+.1f}%" if isinstance(v, (int, float)) else None


def _identity_html(c: dict[str, Any]) -> str:
    """Company name, 'Sector · Industry' and the industry check row; absent fields render nothing."""
    parts: list[str] = []
    if c.get("company_name"):
        parts.append(f'<div class="co-name">{_esc(c["company_name"])}</div>')
    line = " · ".join(str(x) for x in (c.get("sector"), c.get("industry")) if x)
    if line:
        parts.append(f'<div class="co-sector">{_esc(line)}</div>')
    segs: list[str] = []
    rel = c.get("rel_perf") or {}
    etf = c.get("sector_etf")
    for key, label in (("1m", "1 month"), ("3m", "3 months")):
        s, e = _ret_pct((rel.get(key) or {}).get("stock")), _ret_pct((rel.get(key) or {}).get("etf"))
        if s is None or e is None:
            continue
        who = f"{c['sector']} ({etf})" if c.get("sector") and etf else (etf or "the market")
        segs.append(f"{label}: stock {s} vs {_esc(who)} {e}")
    if segs:
        parts.append(f'<div class="co-check"><strong>Industry check</strong> &middot; {" &middot; ".join(segs)}</div>')
    return "".join(parts)


def _extra_bullets_html(c: dict[str, Any]) -> str:
    """Conviction, the industry check, the figure check, the screen's exact figures (from the JSON, by code) and the
    write-up's sources."""
    parts = []
    if c.get("review"):
        parts.append(f'<div class="risk-flag"><strong>Review:</strong> {_rich(c["review"])}</div>')
    if c.get("conviction"):
        parts.append(f'<div class="drivers"><strong>Conviction:</strong> {_rich(c["conviction"])}</div>')
    if c.get("industry_check"):
        parts.append(f'<div class="drivers"><strong>Against its industry:</strong> {_rich(c["industry_check"])}</div>')
    if c.get("number_check"):
        parts.append(f'<div class="risk-flag"><strong>Number check:</strong> {_rich(c["number_check"])}</div>')
    reasons = c.get("screen_reasons") or []
    if reasons:
        items = "".join(f"<li>{_esc(r)}</li>" for r in reasons)
        parts.append(f'<details class="drivers"><summary>The screen\'s exact figures</summary><ul>{items}</ul></details>')
    if c.get("sources"):
        parts.append(f'<div class="drivers"><strong>Sources:</strong> {_rich(c["sources"])}</div>')
    return "".join(parts)


def _md_section(report_text: str, heading: str) -> str:
    """A `## heading` section's text, up to the next `## ` heading or card."""
    m = re.search(rf"^##\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|^###\s+\[|\Z)", report_text,
                  re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def _md_section_html(report_text: str, heading: str, title: str) -> str:
    """A report section the critic or the code wrote, as a panel of lines (links kept, markdown marks stripped)."""
    body = _md_section(report_text, heading)
    if not body:
        return ""
    lines = [re.sub(r"^\s*[-*]\s+", "", ln).replace("**", "").replace("`", "").strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln and ln != "---" and not ln.startswith("|---")]
    if not lines:
        return ""
    items = "".join(f"<li>{_rich(ln)}</li>" for ln in lines[:60])
    return f'<section class="panel"><h2>{_esc(title)}</h2><ul class="rej-list">{items}</ul></section>'


def _portfolio_panel_html(report_text: str, portfolio_payload: dict[str, Any] | None = None) -> str:
    """Render the Portfolio Action Plan panel from verified portfolio JSON + analyst Markdown."""
    body = _md_section(report_text, "Portfolio Action Plan")
    if not portfolio_payload and not body:
        return ""

    parts: list[str] = []
    if portfolio_payload:
        s = portfolio_payload.get("summary") or {}
        rd = portfolio_payload.get("risk_diagnostics") or {}
        tax = rd.get("tax_calendar") or {}
        net_usd = s.get("net_unrealized_usd") or 0.0
        net_pct = s.get("net_unrealized_pct")
        net_cls = "kpi-long" if net_usd >= 0 else "kpi-short"
        net_str = f"${net_usd:+,.0f}" + (f" ({net_pct:+.1f}%)" if net_pct is not None else "")
        parts.append(
            '<div class="port-kpi-row">'
            f'<div class="port-kpi"><div class="kpi-lbl">Account Value</div><div class="port-kpi-val">${(s.get("total_account_value") or 0):,.2f}</div></div>'
            f'<div class="port-kpi"><div class="kpi-lbl">Unrealized P&amp;L</div><div class="port-kpi-val {net_cls}">{_esc(net_str)}</div></div>'
            f'<div class="port-kpi"><div class="kpi-lbl">Unrealized Gains / Losses</div><div class="port-kpi-val">${(s.get("total_unrealized_gains_usd") or 0):+,.0f} / ${(s.get("total_unrealized_losses_usd") or 0):+,.0f}</div></div>'
            f'<div class="port-kpi"><div class="kpi-lbl">Tax Year ({tax.get("tax_year", "")})</div><div class="port-kpi-val kpi-accent">{tax.get("days_left_in_tax_year", "n/a")}d left</div></div>'
            f'<div class="port-kpi"><div class="kpi-lbl">Holdings</div><div class="port-kpi-val">{s.get("core_count", 0)} core · {s.get("small_count", 0)} small</div></div>'
            '</div>'
        )
        alerts: list[str] = []
        for c in rd.get("conflicting_pairs") or []:
            alerts.append(f"<strong>Conflicting Hedge ({_esc(c['inverse_symbol'])} vs {_esc(c['long_symbol'])}):</strong> {_esc(c['summary'])}")
        dec = rd.get("leveraged_decay_summary") or {}
        if dec.get("count"):
            alerts.append(
                f"<strong>Daily-Reset Decay Drag ({dec['count']} ETFs):</strong> {_esc(', '.join(dec.get('symbols') or []))} "
                f"hold ${(dec.get('market_value') or 0):,.2f} with ${(dec.get('unrealized_usd') or 0):+,.2f} unrealized P&amp;L."
            )
        conc = rd.get("concentrated_positions") or []
        if conc:
            conc_txt = ", ".join(f"{c['symbol']} {c['weight_pct']:.1f}%" for c in conc)
            alerts.append(f"<strong>Concentration:</strong> {_esc(conc_txt)} (top 3 = {rd.get('top3_weight_pct', 0):.1f}% of account).")
        opts = rd.get("active_options") or []
        if opts:
            opt_txt = "; ".join(
                f"{o['symbol']} (qty {o['qty']:g}, val ${(o.get('market_value') or 0):,.2f}, P&L ${(o.get('gain_usd') or 0):+,.2f})"
                for o in opts
            )
            alerts.append(f"<strong>Active Options ({len(opts)}):</strong> {_esc(opt_txt)}.")
        open_ords = rd.get("open_orders") or []
        if open_ords:
            stops_n = sum(1 for o in open_ords if o.get("is_downside_stop"))
            ord_txt = "; ".join(
                f"{o['symbol']} {o['action']} {o['qty']:g} {o['price_raw']} ({o['timing']})"
                for o in open_ords[:12]
                if o.get("qty") is not None
            )
            more_ord = f" (+{len(open_ords) - 12} more)" if len(open_ords) > 12 else ""
            alerts.append(
                f"<strong>Open Standing Orders ({len(open_ords)}; {stops_n} downside stop(s)):</strong> "
                f"{_esc(ord_txt)}{_esc(more_ord)}."
            )
        if tax.get("taxable"):
            alerts.append(
                f"<strong>Taxable Account Window:</strong> Wait until after {_esc(tax.get('wash_sale_clear_date', ''))} "
                "to re-enter any harvested security to avoid a 30-day wash sale."
            )
        if alerts:
            parts.append('<div class="port-alerts">' + "".join(f'<div class="port-alert">{a}</div>' for a in alerts) + "</div>")

        core = portfolio_payload.get("core_positions") or []
        if core:
            rows = []
            for p in core:
                act = str(p.get("preliminary_action") or "HOLD_WATCH").replace("_", " ")
                act_cls = (
                    "verdict-bad"
                    if any(w in act for w in ("UNWIND", "CUT", "EXIT", "HARVEST"))
                    else ("verdict-ok" if "PROFIT" in act else "verdict-wait")
                )
                g_usd = p.get("live_gain_usd")
                g_pct = p.get("live_gain_pct")
                g_cls = "kpi-long" if (g_usd or 0) >= 0 else "kpi-short"
                g_str = (f"${g_usd:+,.0f} ({g_pct:+.1f}%)" if g_usd is not None and g_pct is not None else "n/a")
                px = p.get("live_price")
                avg = p.get("avg_cost")
                px_str = f"${px:.2f} / ${avg:.2f}" if px is not None and avg is not None else (f"${px:.2f}" if px is not None else "n/a")
                tech = p.get("technicals") or {}
                sup = f"Sup ${tech['support_level']:.2f}" if tech.get("support_level") else "Sup n/a"
                res = f"Res ${tech['resistance_level']:.2f}" if tech.get("resistance_level") else "Res n/a"
                trend_s = f"{str(tech.get('trend', 'UNKNOWN')).replace('_', ' ')} · {sup} · {res}"
                yahoo = f"https://finance.yahoo.com/quote/{quote(str(p['symbol']))}"
                rows.append(
                    f'<tr><td><a class="tk-link" href="{_esc(yahoo)}" target="_blank" rel="noopener"><strong>{_esc(p["symbol"])}</strong></a></td>'
                    f'<td><span class="verdict {act_cls}">{_esc(act)}</span></td>'
                    f'<td>${(p.get("live_market_value") or 0):,.2f}</td>'
                    f'<td>{(p.get("live_weight_pct") or 0):.1f}%</td>'
                    f'<td>{_esc(px_str)}</td>'
                    f'<td class="{g_cls}">{_esc(g_str)}</td>'
                    f'<td class="muted">{_esc(trend_s)}</td></tr>'
                )
            parts.append(
                '<div class="table-wrap" style="margin-bottom:16px;"><table><thead>'
                '<tr><th>Ticker</th><th>Priority Tag</th><th>Value</th><th>% Acct</th><th>Price / Avg</th><th>Unrealized P&amp;L</th><th>Trend &amp; Chart Levels</th></tr>'
                '</thead><tbody>' + "".join(rows) + "</tbody></table></div>"
            )

    if body:
        items_html: list[str] = []
        for raw_ln in body.splitlines():
            ln = raw_ln.strip()
            if not ln or ln == "---" or ln.startswith("|---"):
                continue
            if re.match(r"^\*\*[^*]+\*\*$", ln):
                items_html.append(f'<h3 class="port-subhead">{_esc(ln.strip("*"))}</h3>')
            else:
                clean = re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", ln)
                items_html.append(f'<div class="port-item">{_rich(clean)}</div>')
        if items_html:
            parts.append('<div class="port-plan">' + "".join(items_html[:120]) + "</div>")

    if portfolio_payload:
        small = portfolio_payload.get("small_positions") or []
        if small:
            s_rows = []
            for p in small:
                tag = (
                    "Active Option"
                    if p.get("is_option")
                    else (
                        "Bankrupt / Merger"
                        if p.get("delisted_or_corp_action")
                        else ("Leveraged Dust" if p.get("leveraged_or_decaying") else ("Tax-Loss Dust" if (p.get("live_gain_usd") or 0) < 0 else "Small Winner"))
                    )
                )
                g_usd = p.get("live_gain_usd")
                cb = p.get("cost_basis")
                s_rows.append(
                    f'<tr><td><strong>{_esc(p["symbol"])}</strong></td>'
                    f'<td>{_esc(tag)}</td>'
                    f'<td>${(p.get("live_market_value") or 0):,.2f}</td>'
                    f'<td>{f"${cb:,.2f}" if cb is not None else "n/a"}</td>'
                    f'<td>{f"${g_usd:+,.2f}" if g_usd is not None else "n/a"}</td>'
                    f'<td class="muted">{_esc((p.get("description") or "")[:48])}</td></tr>'
                )
            parts.append(
                f'<details class="port-details"><summary>Small Lots, Leveraged Dust &amp; Delisted Cleanup ({len(small)} holdings)</summary>'
                '<div class="table-wrap" style="margin-top:10px;"><table><thead>'
                '<tr><th>Symbol</th><th>Group</th><th>Value</th><th>Cost Basis</th><th>Gain / Loss</th><th>Description</th></tr>'
                '</thead><tbody>' + "".join(s_rows) + "</tbody></table></div></details>"
            )

    return '<section class="panel port-panel" style="margin-top:26px;"><h2>Portfolio Action Plan</h2>' + "".join(parts) + "</section>"


def _render_card_html(c: dict[str, Any]) -> str:
    is_long = c["direction"] == "LONG"
    badge_cls = "badge-long" if is_long else "badge-short"
    side_label = "INVESTING LONG" if is_long else "SHORT"
    counter_label = "How This Fails (Invalidation)" if is_long else "Squeeze / Upside Hazard"

    sec_links_html = ""
    if c.get("sec_urls"):
        links = " ".join(
            f'<a class="sec-link" href="{_esc(u)}" target="_blank" rel="noopener">SEC Filing {idx + 1}</a>'
            for idx, u in enumerate(c["sec_urls"][:3])
        )
        sec_links_html = f'<div class="sec-links">{links}</div>'

    flag_html = (
        f'<div class="risk-flag"><strong>Risk Flag:</strong> {_rich(c["risk_flags"])}</div>'
        if c.get("risk_flags")
        else ""
    )
    rvol_str = f"{c['rvol_20d']:.2f}x" if c.get("rvol_20d") is not None else "N/A"
    sources_parts = [
        f'<div class="drivers"><strong>{label}:</strong><br>{_rich(c[key])}</div>'
        for key, label in (("catalyst_check", "What the filings and news say"), ("thesis", "The business case"))
        if c.get(key)
    ]
    sources_html = "".join(sources_parts)
    yahoo = f"https://finance.yahoo.com/quote/{quote(str(c['ticker']))}"

    opt = c.get("options_flow") or {}
    options_html = ""
    if opt.get("has_options"):
        bias = str(opt.get("flow_bias", "NEUTRAL")).upper()
        bias_cls = "opt-bull" if bias == "BULLISH" else ("opt-bear" if bias == "BEARISH" else "opt-neut")
        pc_str = f"{opt['put_call_volume_ratio']:.2f}" if opt.get("put_call_volume_ratio") is not None else "N/A"
        iv_str = f"{opt['atm_iv'] * 100:.1f}%" if opt.get("atm_iv") is not None else "N/A"
        spr_str = f"{opt['avg_atm_spread_pct'] * 100:.1f}%" if opt.get("avg_atm_spread_pct") is not None else "N/A"
        if opt.get("options_liquid"):
            liq_str = "Liquid"
        elif opt.get("avg_atm_spread_pct") is None and opt.get("quotes_available") is False:
            liq_str = "No live quotes"
        else:
            liq_str = "Thin/Wide"
        unusual_note = ""
        top_u = opt.get("top_unusual_contracts") or []
        if top_u:
            u0 = top_u[0]
            unusual_note = (
                f'<div class="opt-top">Top unusual: {_esc(u0.get("type"))} ${_esc(u0.get("strike"))} '
                f'({_esc(u0.get("expiry"))}) · Vol {int(u0.get("volume", 0)):,} / OI {int(u0.get("open_interest", 0)):,} '
                f'({u0.get("vol_oi_ratio")}x)</div>'
            )
        gex_note = ""
        gex = opt.get("gex") or {}
        if gex.get("available") and gex.get("summary"):
            gex_note = f'<div class="opt-top">Dealer GEX: {_esc(gex["summary"])}</div>'
        options_html = (
            f'<div class="options-box">'
            f'<div class="opt-head"><span class="opt-title">Options Flow &amp; Chain</span>'
            f'<span class="opt-pill {bias_cls}">{_esc(bias)} · {_esc(liq_str)}</span></div>'
            f'<div class="opt-meta">P/C Vol <strong>{pc_str}</strong> · '
            f'Calls <strong>{int(opt.get("total_call_volume", 0)):,}</strong> / '
            f'Puts <strong>{int(opt.get("total_put_volume", 0)):,}</strong> · '
            f'ATM IV <strong>{iv_str}</strong> · Spread <strong>{spr_str}</strong></div>'
            f'{unusual_note}{gex_note}</div>'
        )
    elif opt:
        # Plain words from the screen's own data, never the write-up's text (which can carry raw field names).
        options_html = (
            f'<div class="options-box"><div class="opt-title">Options Flow &amp; Chain</div>'
            f'<div class="opt-meta">{_esc(options_unavailable_text(opt))}</div></div>'
        )

    pb = c.get("options_playbook") or {}
    playbook_html = ""
    if pb.get("steps"):
        opt_word = ("Call" if is_long else "Put") if pb.get("available", True) else "Stock"
        steps_li = "".join(f"<li>{_esc(s)}</li>" for s in pb["steps"])
        strikes_badge = ""
        if pb.get("long_strike") is not None:
            k_str = f"Buy ${pb['long_strike']:g} {opt_word}"
            if pb.get("short_strike") is not None:
                k_str += f" / Sell ${pb['short_strike']:g} {opt_word}"
            if pb.get("expiry"):
                k_str += f" · Exp {pb['expiry']}"
            if pb.get("short_strike") is not None:
                schwab_strat = pb.get("schwab_strategy") or f"Vertical {opt_word} Spread"
                entry_type = pb.get("schwab_entry_order_type") or "Net Debit"
                k_str += f" · Schwab: {schwab_strat} (1-Order {entry_type})"
            strikes_badge = f'<div class="pb-strikes">{_esc(k_str)}</div>'
        playbook_html = (
            f'<div class="playbook-box">'
            f'<div class="pb-head"><span class="pb-title">How to Lay This {opt_word} Trade (Educational Blueprint)</span>'
            f'<span class="pb-veh">{_esc(pb.get("recommended_vehicle", ""))}</span></div>'
            f'{strikes_badge}'
            f'<ul class="pb-steps">{steps_li}</ul>'
            f'</div>'
        )

    guard = c.get("portfolio_guard") or {}
    guard_html = ""
    if guard.get("status"):
        g_status = str(guard["status"]).upper()
        g_cls = "opt-bull" if g_status == "CLEAR" else ("opt-bear" if g_status == "CONCENTRATED" else "opt-neut")
        g_flags = "".join(f'<div class="opt-top">{_esc(fl)}</div>' for fl in (guard.get("flags") or []))
        guard_html = (
            f'<div class="options-box">'
            f'<div class="opt-head"><span class="opt-title">Portfolio Overlap &amp; Risk Budget</span>'
            f'<span class="opt-pill {g_cls}">{_esc(g_status)}</span></div>'
            f'<div class="opt-meta">{_esc(guard.get("size_note", ""))}</div>'
            f'{g_flags}</div>'
        )

    return f"""
    <article class="card" data-side="{_esc(c['direction'])}" data-bucket="{c['bucket']}">
      <div class="card-top">
        <div>
          <span class="badge {badge_cls}">{side_label}</span>
          <span class="bucket-pill">Bucket {c['bucket']} · {_esc(c['horizon'])}</span>
          <h3 class="ticker"><a class="tk-link" href="{_esc(yahoo)}" target="_blank" rel="noopener">{_esc(c['ticker'])}</a> <a class="chart-chip" href="{_esc(yahoo)}" target="_blank" rel="noopener">Chart</a></h3>
          {_identity_html(c)}
        </div>
        <div class="rr-box">
          <div class="rr-val">{c['reward_risk_ratio']:.2f}x</div>
          <div class="rr-lbl">Reward / Risk</div>
        </div>
      </div>

      <div class="plain-box">
        <div class="plain-title">Plain-English Takeaway</div>
        <p>{_rich(c['plain_english'] or c['drivers'])}</p>
      </div>

      {_svg_price_ladder(c)}
      {_levels_line(c)}

      <div class="metrics-grid">
        <div><span class="m-lbl">Ref Price</span><strong>${c['ref_price']:.2f}</strong></div>
        <div><span class="m-lbl">Entry Zone</span><strong>${c['entry_low']:.2f}–${c['entry_high']:.2f}</strong></div>
        <div><span class="m-lbl">Market Cap</span><strong>{_fmt_mcap(c.get('market_cap'))}</strong></div>
        <div><span class="m-lbl">Volume vs usual</span><strong>{rvol_str}</strong></div>
      </div>

      {options_html}
      {playbook_html}
      {guard_html}

      <div class="drivers"><strong>Why it was picked:</strong> {_rich(c['drivers'])}</div>
      {_extra_bullets_html(c)}
      {sources_html}
      {flag_html}
      <div class="counter"><strong>{counter_label}:</strong> {_rich(c['counter_thesis'])}</div>
      {sec_links_html}
    </article>
    """


BUCKET_LABELS = {
    "bucket_1": "Bucket 1 · 1-5d",
    "bucket_2": "Bucket 2 · 2-8w",
    "bucket_3": "Bucket 3 · 1-6m+",
    "bucket_4": "Bucket 4 · ETF & Multi-Asset",
}


def _pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "n/a"
    return f"{x * 100:+.2f}%" if signed else f"{x * 100:.2f}%"


def _reading_html(label: str, r: dict[str, Any] | None, extra: str = "",
                  mean_text: str = "mean {} vs IWM after costs") -> str:
    if r is None:
        return ""
    mean = mean_text.format(_pct(r["mean"])) if r.get("mean") is not None else "no closed picks yet"
    return (
        f'<div class="sc-line"><strong>{_esc(label)}</strong>{extra}: {_esc(r["reading"])} '
        f'<span class="muted">({_esc(mean)}; {_esc(r["range_line"])})</span></div>'
    )


def _ted_30d_html(t: dict[str, Any] | None) -> str:
    """Ted's 30-day line (Win %, Avg R, mean 5-day return, mean 20-day alpha vs IWM), beside the benchmark verdict."""
    if not t:
        return ""

    def _f(v: Any, fmt: str) -> str:
        return fmt.format(v) if v is not None else "n/a"

    text = (
        f"{t.get('closed_signals', 0)} of {t.get('total_signals', 0)} closed · Win {_f(t.get('win_pct'), '{:.1f}%')} · "
        f"Avg R {_f(t.get('avg_r_multiple'), '{:+.2f}')} · mean 5-day {_f(t.get('mean_ret_5d_pct'), '{:+.2f}%')} · "
        f"mean 20-day alpha vs IWM {_f(t.get('mean_alpha_iwm_20d_pct'), '{:+.2f}%')}"
    )
    return (
        f'<div class="sc-line"><strong>Last 30 days (Ted\'s stats)</strong>: {_esc(text)} '
        '<span class="muted">(raw moves from the ref price, before costs)</span></div>'
    )


def _scorecard_html(scorecard: dict[str, Any] | None) -> str:
    """Scorecard block: all-time, current setup, long/short, screen alone, never-priced and last-price counts."""
    if not scorecard:
        return '<p class="muted">The scorecard fills in as picks close. None have yet.</p>'
    rows: list[str] = []
    for key in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
        b = scorecard.get("buckets", {}).get(key)
        if not b:
            continue
        n = b["n_closed"]
        if b.get("too_few"):
            all_time = (f"too few to judge yet ({n} of {b.get('min_closed', 20)} picks closed): "
                        "no information either way, not a warning sign")
        else:
            all_time = f"{n} closed, {b['pct_beat']:.1f}% BEAT, mean {_pct(b['mean_excess'])} vs IWM after costs"
        lines = [f'<div class="sc-line"><strong>All time</strong>: {_esc(all_time)}</div>']
        cs = b.get("current_setup")
        if cs is not None:
            lines.append(_reading_html("Current setup", cs, f' <span class="muted">({_esc(cs.get("since_text", ""))})</span>'))
        lg, sh = b.get("long", {}), b.get("short", {})
        lines.append(
            f'<div class="sc-line"><strong>Long</strong>: {lg.get("n", 0)} closed, mean {_pct(lg.get("mean"))} · '
            f'<strong>Short</strong>: {sh.get("n", 0)} closed, mean {_pct(sh.get("mean"))} '
            f'<span class="muted">({_esc(b.get("short_note", ""))})</span></div>'
        )
        vm = sh.get("vs_market")
        if vm is not None:
            lines.append(_reading_html(
                "Shorts vs the market", vm, "",
                mean_text="mean {} beyond IWM's move, after costs",
            ))
        fill = b.get("fill") or {}
        if fill.get("inside_zone") is not None:
            lines.append(_reading_html(
                "Filled inside the entry zone", fill["inside_zone"],
                f' <span class="muted">({fill.get("outside_zone_n", 0)} opened outside it; '
                "all picks are entered at the next open)</span>",
                mean_text="mean {} (longs vs IWM, shorts vs the market)",
            ))
        sa = b.get("screen_alone")
        if sa is not None and (sa.get("has_rows") or sa.get("n")):
            lines.append(_reading_html("Screen alone", sa))
        counts = []
        if b.get("no_entry"):
            counts.append(f"{b['no_entry']} never priced")
        if b.get("data_gap"):
            counts.append(f"{b['data_gap']} closed on last price (data stopped)")
        if b.get("void"):
            counts.append(f"{b['void']} not graded (price history re-stated with no split to explain it)")
        if counts:
            lines.append(f'<div class="sc-line muted">{_esc("; ".join(counts))}</div>')
        lines.append(_ted_30d_html((scorecard.get("ted_30d") or {}).get("buckets", {}).get(key)))
        rows.append(f'<div class="sc-bucket"><h3>{_esc(BUCKET_LABELS[key])}</h3>{"".join(lines)}</div>')
    return '<div class="sc-grid">' + "".join(rows) + "</div>" + _breakdowns_html(scorecard)


TRIGGER_LABELS = {
    "volume_trend": "heavy volume in an uptrend", "breakout_55d": "55-day breakout", "breakout_20d": "20-day breakout",
    "gap_8k": "gap up on a company filing", "breakdown": "breakdown below support", "negative_8k": "negative filing",
    "failed_earnings": "failed earnings reaction", "insider_cluster": "insiders buying together",
    "insider_selling": "officers selling", "short_squeeze": "short squeeze setup", "swing_long": "swing long",
    "lower_high": "lower high under the 50-day average", "value": "value", "quality_growth": "quality growth",
    "accruals": "profits ahead of cash", "cash_runway": "short cash runway with a shelf",
    "altman_distress": "balance-sheet distress", "options_flow": "unusual options trading",
}


def _breakdowns_html(scorecard: dict[str, Any]) -> str:
    """All buckets together, by the analyst's conviction and by what triggered the pick."""
    parts: list[str] = []
    note = scorecard.get("breakdown_note", "")
    for title, key, label_of in (
        ("By the analyst's conviction (1 low, 5 high)", "by_conviction", lambda k: k),
        ("By what triggered the pick", "by_trigger", lambda k: TRIGGER_LABELS.get(k, k.replace("_", " "))),
        ("By whether the critic reviewed the card", "by_review", lambda k: k),
    ):
        groups = scorecard.get(key) or {}
        if not groups:
            continue
        body = "".join(
            _reading_html(label_of(k), r, mean_text="mean {} (longs vs IWM, shorts vs the market)")
            for k, r in groups.items()
        )
        parts.append(f'<div class="sc-bucket"><h3>{_esc(title)}</h3>{body}</div>')
    if not parts:
        return ""
    return f'<div class="sc-grid">{"".join(parts)}</div><p class="muted">{_esc(note)}</p>'


STALE_JS = """
    (function () {
      var root = document.querySelector('[data-run-date]');
      var banner = document.getElementById('stale-banner');
      if (!root || !banner) return;
      if (/\\d{4}-\\d{2}-\\d{2}\\.html$/.test(location.pathname)) return;  // a day picked on purpose is not late
      var runDate = root.getAttribute('data-run-date');
      var parts = {};
      new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', year: 'numeric', month: '2-digit',
        day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'})
        .formatToParts(new Date()).forEach(function (p) { parts[p.type] = p.value; });
      var d = new Date(Date.UTC(+parts.year, +parts.month - 1, +parts.day));
      var minutes = (+parts.hour) * 60 + (+parts.minute);
      function pad(n) { return (n < 10 ? '0' : '') + n; }
      function iso(x) { return x.getUTCFullYear() + '-' + pad(x.getUTCMonth() + 1) + '-' + pad(x.getUTCDate()); }
      function prevWeekday(x) { do { x = new Date(x.getTime() - 86400000); } while (x.getUTCDay() === 0 || x.getUTCDay() === 6); return x; }
      var dow = d.getUTCDay();
      var expected;
      if (dow >= 1 && dow <= 5) { expected = (minutes >= 510) ? d : prevWeekday(d); }
      else { expected = d; while (expected.getUTCDay() === 0 || expected.getUTCDay() === 6) { expected = new Date(expected.getTime() - 86400000); } }
      if (runDate < iso(expected)) { banner.hidden = false; }
    })();
"""


# Beside the pages; every write rewrites it, so an old page still lists newer dates. An .html file because the
# Life OS server hands out only .html pages (life-os/sync_server.py _STATIC_ALLOW).
DATES_FILE_NAME = "dates.html"


def dates_doc(dates: list[str]) -> str:
    """The shared date list every page fetches on load (newest first), as a tiny page holding one JSON block."""
    data = json.dumps(sorted(set(dates), reverse=True))
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>equity pulse dates</title></head>'
            f'<body><script id="ep-dates" type="application/json">{data}</script></body></html>\n')


def _date_nav_html(run_date: str, dates: list[str]) -> str:
    """One line however many runs exist: Older / a dropdown of every date / Newer / Latest. Built from the dates
    known at render time; DATE_NAV_JS rebuilds it from dates.html so the list is never frozen at the page's day."""
    ds = sorted(set(dates) | ({run_date} if re.fullmatch(r"\d{4}-\d{2}-\d{2}", run_date or "") else set()), reverse=True)
    if not ds:
        return ""
    i = ds.index(run_date) if run_date in ds else 0
    older = ds[i + 1] if i + 1 < len(ds) else None
    newer = ds[i - 1] if i > 0 else None

    def step(d: str | None, label: str, cls: str = "") -> str:
        if d is None:
            return f'<span class="date-step off {cls}">{label}</span>'
        return f'<a class="date-step {cls}" href="{_esc(d)}.html">{label}</a>'

    opts = "".join(f'<option value="{_esc(d)}"{" selected" if d == run_date else ""}>{_esc(d)}</option>' for d in ds)
    latest = (f'<a class="date-step latest" href="index.html">Latest</a>' if newer is not None
              else '<span class="date-step latest off">Latest</span>')
    return (
        '<nav class="date-nav" id="date-nav" aria-label="Other days">'
        f'{step(older, "&lsaquo; Older")}'
        f'<select class="date-pick" aria-label="Pick a day" '
        f"onchange=\"location.href=this.value + '.html'\">{opts}</select>"
        f'{step(newer, "Newer &rsaquo;")}{latest}</nav>'
    )


DATE_NAV_JS = """
    (function () {
      var nav = document.getElementById('date-nav');
      var root = document.querySelector('[data-run-date]');
      if (!nav || !root || !window.fetch) return;
      fetch('dates.html', {cache: 'no-store'})
        .then(function (r) { return r.ok ? r.text() : ''; })
        .then(function (t) {
          var m = /<script id="ep-dates" type="application\\/json">([^<]*)<\\/script>/.exec(t);
          if (m) apply(JSON.parse(m[1]));
        })
        .catch(function () {});  // no list (a local file, a failed fetch): the bar built with the page stays
    function apply(ds) {
      if (!ds || !ds.length) return;
      var cur = root.getAttribute('data-run-date');
      var i = ds.indexOf(cur);
      if (i < 0) return;
      var sel = nav.querySelector('select');
      sel.innerHTML = '';
      ds.forEach(function (d) {
        var o = document.createElement('option'); o.value = d; o.textContent = d; o.selected = (d === cur); sel.appendChild(o);
      });
      var steps = nav.querySelectorAll('.date-step');
      function set(el, d) {
        if (!el) return;
        if (d) { var a = document.createElement('a'); a.className = el.className.replace(' off', '');
          a.href = d.indexOf('.html') > 0 ? d : d + '.html'; a.innerHTML = el.innerHTML; el.replaceWith(a); }
      }
      set(steps[0], i + 1 < ds.length ? ds[i + 1] : null);
      set(steps[1], i > 0 ? ds[i - 1] : null);
      set(steps[2], i > 0 ? 'index.html' : null);
    }
    })();
"""


def _banners_html(ctx: dict[str, Any], run_date: str) -> str:
    parts = [f'<div class="banner">{_esc(b)}</div>' for b in ctx.get("banners", [])]
    parts.append(
        # Shown by STALE_JS only on the latest view (index.html) when today's brief is missing; a day picked from
        # the date bar is never "late".
        '<div id="stale-banner" class="banner stale" hidden>Today\'s brief isn\'t out yet. This is the latest one.</div>'
    )
    return "".join(parts)


def _friendly_date(run_date: str) -> str:
    """'2026-12-09' -> 'Wed, Dec 9, 2026'; anything else is shown as given."""
    try:
        d = dt.date.fromisoformat(run_date)
    except (TypeError, ValueError):
        return str(run_date)
    return f"{d:%a}, {d:%b} {d.day}, {d.year}"


def _checks_html(ctx: dict[str, Any]) -> str:
    checks = ctx.get("checks")
    if checks is None:
        return ""
    if not checks:
        return '<div class="checks checks-ok">Checks: all passing</div>'
    items = "".join(f"<li>{_esc(c)}</li>" for c in checks)
    return f'<div class="checks checks-bad"><strong>Checks:</strong><ul>{items}</ul></div>'


def _status_html(ctx: dict[str, Any]) -> str:
    status = ctx.get("status")
    if not status:
        return ""
    days = " · ".join(f"{_esc(d[5:])}: {_esc(w)}" for d, w in status.get("days", []))
    return f'<div class="status-strip"><div>{_esc(status.get("line", ""))}</div><div class="muted">{days}</div></div>'


def _tos_exports_html(tos_exports: dict[str, str] | None) -> str:
    if not tos_exports:
        return ""
    chips: list[str] = []
    if tos_exports.get("watchlist"):
        chips.append(f'<a class="tos-chip" href="{_esc(tos_exports["watchlist"])}" download>Watchlist (.csv)</a>')
    if tos_exports.get("thinkscript"):
        chips.append(f'<a class="tos-chip" href="{_esc(tos_exports["thinkscript"])}" download>Chart Levels (.ts)</a>')
    if not chips:
        return ""
    return '<div class="tos-strip" aria-label="thinkorswim exports"><span class="tos-lbl">thinkorswim:</span>' + "".join(chips) + "</div>"


def render_report_html(
    report_text: str,
    candidates_payload: dict[str, Any] | None = None,
    available_dates: list[str] | None = None,
    ctx: dict[str, Any] | None = None,
    portfolio_payload: dict[str, Any] | None = None,
    tos_exports: dict[str, str] | None = None,
) -> str:
    """Render a daily Markdown report + candidates JSON into a standalone graphic HTML dashboard.

    `ctx` carries the pipeline's own page furniture: `banners` (list of sentences), `only_banner`
    (render no cards or panels), `scorecard`, `status` ({"line", "days"}), `checks` (list of FAIL
    sentences; empty = all passing; None = not evaluated) and `run_date`.
    """
    ctx = ctx or {}
    payload = candidates_payload or {}
    run_date = ctx.get("run_date") or payload.get("run_date") or (
        re.search(r"(\d{4}-\d{2}-\d{2})", report_text).group(1)
        if re.search(r"(\d{4}-\d{2}-\d{2})", report_text)
        else "Latest"
    )
    macro = payload.get("macro", {})
    prev_acc = payload.get("previous_day_accuracy", {})
    stats = payload.get("stats", {})

    choppy = bool(macro.get("choppy_regime", False))
    market_mood = _extract_bullet(report_text, "Market Mood") or (
        "Small-cap stocks (IWM) are trading below their 50-day trend—choppy regime, be selective."
        if choppy
        else "Broad small-cap trend is steady—normal conviction thresholds apply."
    )

    cards = _parse_cards_from_report(report_text, payload)
    long_cards = [c for c in cards if c["direction"] == "LONG"]
    short_cards = [c for c in cards if c["direction"] == "SHORT"]

    # Prior-day accuracy panel
    prev_items = prev_acc.get("items", [])
    hit_rate = prev_acc.get("beat_rate_pct")
    mean_excess = prev_acc.get("mean_excess_pct")
    hit_display = f"{hit_rate:.1f}%" if hit_rate is not None else "Pending"
    pf_display = f"{mean_excess:+.2f}%" if mean_excess is not None else "—"
    hit_bar_w = max(0.0, min(100.0, float(hit_rate or 0.0)))
    ted_hit = prev_acc.get("hit_rate_pct")
    ted_hit_display = f"{ted_hit:.1f}%" if ted_hit is not None else "Pending"
    ted_pf = prev_acc.get("profit_factor")
    ted_pf_display = f"{ted_pf}" if ted_pf is not None else "—"

    if prev_items:
        rows_html = []
        for it in prev_items:
            v = str(it.get("verdict", "PENDING")).upper()
            v_cls = "verdict-ok" if v == "BEAT" else ("verdict-bad" if v == "LAGGED" else "verdict-wait")
            lp = f"${it['latest_price']:.2f}" if it.get("latest_price") is not None else "Pending"
            nr = f"{it['next_day_return_pct']:+.2f}%" if it.get("next_day_return_pct") is not None else "Pending"
            rows_html.append(
                f"<tr><td><strong>{_esc(it['ticker'])}</strong></td>"
                f"<td>{_esc(it['direction'])}</td>"
                f"<td>B{it['bucket']}</td>"
                f"<td>${it['ref_price']:.2f}</td>"
                f"<td>{lp}</td>"
                f"<td>{nr}</td>"
                f'<td><span class="verdict {v_cls}">{_esc(v)}</span></td>'
                f"<td>{_esc(it.get('outcome_status', 'OPEN'))}</td></tr>"
            )
        prev_table_html = (
            '<div class="table-wrap"><table><thead>'
            "<tr><th>Ticker</th><th>Side</th><th>Bucket</th><th>Ref Price</th><th>Latest Close</th><th>Return since ref</th><th>Verdict vs IWM</th><th>Status</th></tr>"
            "</thead><tbody>"
            + "".join(rows_html)
            + "</tbody></table></div>"
        )
    else:
        prev_table_html = (
            f'<p class="muted">{_esc(prev_acc.get("plain_english_summary", "No prior-day recommendations recorded yet—today’s logged picks will be graded automatically on the next trading day."))}</p>'
        )

    # Filtered-out tickers panel
    rejected_map = stats.get("rejected", {})
    rejected_items = "".join(
        f'<li><strong>{_esc(sym)}</strong> — {_esc(reason.replace("_", " "))}</li>'
        for sym, reason in list(rejected_map.items())[:12]
    )
    if len(rejected_map) > 12:  # never a silent cut
        rejected_items += f'<li class="muted">and {len(rejected_map) - 12} more</li>'
    rejected_html = (
        f'<ul class="rej-list">{rejected_items}</ul>'
        if rejected_items
        else '<p class="muted">No tickers were filtered out by the liquidity rules in this snapshot.</p>'
    )

    date_links = _date_nav_html(run_date, available_dates or [])
    tos_strip = "" if ctx.get("only_banner") else _tos_exports_html(tos_exports)

    long_html = (
        "".join(_render_card_html(c) for c in long_cards)
        if long_cards
        else '<div class="empty-card">No setups: no Investing (Long) recommendation passed every threshold in this scan.</div>'
    )
    short_html = (
        "".join(_render_card_html(c) for c in short_cards)
        if short_cards
        else '<div class="empty-card">No setups: no Short recommendation passed every threshold in this scan.</div>'
    )

    mood_cls = "mood-choppy" if choppy else "mood-steady"
    mood_tag = "Choppy market" if choppy else "Steady market"

    scorecard = ctx.get("scorecard") or payload.get("scorecard")
    main_html = "" if ctx.get("only_banner") else f"""{_summary_html(report_text)}
    <section class="kpi-row">
      <div class="kpi"><div class="kpi-lbl">Investing (Long)</div><div class="kpi-val kpi-long">{len(long_cards)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Short Setups</div><div class="kpi-val kpi-short">{len(short_cards)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Prior-Day Beat Rate vs IWM</div><div class="kpi-val kpi-accent">{_esc(hit_display)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Prior-Day Mean Excess</div><div class="kpi-val">{_esc(pf_display)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Prior-Day Hit Rate</div><div class="kpi-val">{_esc(ted_hit_display)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Prior-Day Profit Factor</div><div class="kpi-val">{_esc(ted_pf_display)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Stocks Studied in Depth</div><div class="kpi-val">{stats.get('total_loaded', len(cards))}</div></div>
    </section>

    <div class="split-2">
      <section class="panel">
        <h2>Plain-English Market Mood</h2>
        <p style="margin:0; color:#e2e8f0;">{_esc(market_mood)}</p>
        <div style="margin-top:14px;">
          <div class="kpi-lbl">Prior-Day Accuracy Summary</div>
          <div class="gauge-track"><div class="gauge-fill" style="width:{hit_bar_w}%"></div></div>
          <p class="muted">{_esc(prev_acc.get('plain_english_summary', 'No prior-day calls graded yet.'))}</p>
        </div>
      </section>

      <section class="panel">
        <h2>Candidate Score Comparison</h2>
        {_svg_score_chart(cards) if cards else '<p class="muted">No candidates scored today.</p>'}
      </section>
    </div>

    <div class="filters" role="group" aria-label="Filter recommendations">
      <button class="filter-btn active" onclick="filterCards('ALL', this)">All ({len(cards)})</button>
      <button class="filter-btn" onclick="filterCards('LONG', this)">Investing Long ({len(long_cards)})</button>
      <button class="filter-btn" onclick="filterCards('SHORT', this)">Shorts ({len(short_cards)})</button>
    </div>

    <h2 class="section-title"><span class="dot dot-long"></span> Investing Recommendations (Long)</h2>
    <section class="cards-grid" id="long-grid">{long_html}</section>

    <h2 class="section-title"><span class="dot dot-short"></span> Short Recommendations</h2>
    <section class="cards-grid" id="short-grid">{short_html}</section>

    {_portfolio_panel_html(report_text, portfolio_payload)}

    <section class="panel" style="margin-top:26px;">
      <h2>Scorecard: do the picks beat holding IWM, after costs?</h2>
      {_scorecard_html(scorecard)}
    </section>

    <section class="panel">
      <h2>Prior-Day Recommendation Accuracy Review</h2>
      {prev_table_html}
    </section>
    {_md_section_html(report_text, "Prior-Day Recommendation Accuracy Review", "Since the last brief: what closed, and lessons")}
    {_md_section_html(report_text, "Scheduled Reminders", "Scheduled Reminders (Action Due Today)")}
    {_md_section_html(report_text, "Performance Assessment", "Performance Assessment (Scheduled Milestone)")}
    {_md_section_html(report_text, "Open Picks Check", "Open picks: news check (flags only; grades are unchanged)")}
    {_md_section_html(report_text, "Rejected / Filtered Candidates", "Rejected / filtered candidates")}

    <section class="panel" style="margin-top:26px;">
      <h2>Filtered Tickers</h2>
      {rejected_html}
    </section>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>equity pulse</title>
  <style>
    :root {{
      --bg: #0b1120;
      --panel: #111827;
      --card: #162033;
      --border: #24324a;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --long: #10b981;
      --short: #f43f5e;
      --warn: #f59e0b;
      --accent: #38bdf8;
      color-scheme: dark;
    }}
    * {{ box-sizing: border-box; }}
    /* Solid dark fallback under the gradient: the Life OS Android WebView left the page white without it. */
    html {{ background-color: var(--bg); }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background-color: var(--bg);
      background-image: radial-gradient(circle at top right, #172554 0%, var(--bg) 42%);
      color: var(--text);
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1220px; margin: 0 auto; padding: 28px 20px 64px; }}
    header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start;
      gap: 16px; margin-bottom: 22px; border-bottom: 1px solid var(--border); padding-bottom: 18px;
    }}
    h1 {{ margin: 0; font-size: 1.75rem; letter-spacing: -0.02em; }}
    .subtitle {{ color: var(--muted); font-size: 0.92rem; margin-top: 4px; }}
    .mood-pill {{
      padding: 6px 12px; border-radius: 999px; font-size: 0.78rem; font-weight: 700; letter-spacing: 0.04em;
    }}
    .mood-choppy {{ background: rgba(245, 158, 11, 0.16); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.45); }}
    .mood-steady {{ background: rgba(16, 185, 129, 0.16); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.45); }}
    .date-nav {{ display: flex; align-items: center; gap: 8px; margin-top: 10px; flex-wrap: nowrap; }}
    .date-step, .date-pick {{
      text-decoration: none; color: #e2e8f0; background: var(--panel); border: 1px solid var(--border);
      padding: 6px 10px; border-radius: 8px; font-size: 0.85rem; white-space: nowrap;
    }}
    .date-pick {{ min-width: 0; flex: 0 1 auto; font-family: inherit; }}
    .date-step.off {{ display: none; }}
    .date-step.latest {{ border-color: var(--accent); }}
    .tos-strip {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 10px; }}
    .tos-lbl {{ color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em; font-weight: 700; }}
    .tos-chip {{
      text-decoration: none; color: #7dd3fc; background: rgba(56, 189, 248, 0.1); border: 1px solid rgba(56, 189, 248, 0.35);
      padding: 4px 10px; border-radius: 8px; font-size: 0.8rem; font-weight: 600;
    }}
    .tos-chip:hover {{ background: rgba(56, 189, 248, 0.2); color: #f8fafc; }}

    .kpi-row {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 14px; margin-bottom: 22px;
    }}
    .kpi {{
      background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 16px;
    }}
    .kpi-lbl {{ color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi-val {{ font-size: 1.65rem; font-weight: 800; margin-top: 4px; }}
    .kpi-long {{ color: var(--long); }}
    .kpi-short {{ color: var(--short); }}
    .kpi-accent {{ color: var(--accent); }}

    .panel {{
      background: var(--panel); border: 1px solid var(--border); border-radius: 16px;
      padding: 20px; margin-bottom: 22px;
    }}
    .panel h2 {{ margin: 0 0 12px; font-size: 1.15rem; }}
    .split-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(320px, 100%), 1fr)); gap: 18px; }}

    .gauge-track {{
      height: 10px; border-radius: 999px; background: #1e293b; overflow: hidden; margin: 10px 0 14px;
    }}
    .gauge-fill {{ height: 100%; background: linear-gradient(90deg, #38bdf8, #10b981); }}

    .filters {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }}
    .filter-btn {{
      background: var(--panel); color: var(--text); border: 1px solid var(--border);
      padding: 7px 14px; border-radius: 10px; cursor: pointer; font-weight: 600; font-size: 0.85rem;
    }}
    .filter-btn.active {{ background: var(--accent); color: #0b1120; border-color: var(--accent); }}

    .section-title {{
      font-size: 1.25rem; margin: 26px 0 14px; display: flex; align-items: center; gap: 10px;
    }}
    .dot {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}
    .dot-long {{ background: var(--long); }}
    .dot-short {{ background: var(--short); }}

    .cards-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(350px, 100%), 1fr)); gap: 18px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 18px;
      display: flex; flex-direction: column; gap: 12px;
    }}
    .card-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }}
    .ticker {{ margin: 6px 0 0; font-size: 1.45rem; letter-spacing: 0.02em; }}
    .tk-link {{ color: inherit; text-decoration: none; }}
    .tk-link:hover {{ text-decoration: underline; }}
    .chart-chip {{ display: inline-block; vertical-align: middle; font-size: 0.68rem; font-weight: 600; letter-spacing: 0; padding: 2px 8px; border: 1px solid var(--muted); border-radius: 999px; color: var(--muted); text-decoration: none; }}
    .chart-chip:hover {{ color: #f8fafc; border-color: #f8fafc; }}
    .co-name {{ font-size: 0.85rem; color: var(--muted); margin-top: 2px; }}
    .co-sector {{ font-size: 0.78rem; color: var(--muted); margin-top: 2px; }}
    .co-check {{ font-size: 0.78rem; color: #cbd5e1; margin-top: 4px; }}
    .badge {{
      display: inline-block; padding: 3px 9px; border-radius: 6px; font-size: 0.72rem; font-weight: 800; letter-spacing: 0.04em;
    }}
    .badge-long {{ background: rgba(16, 185, 129, 0.18); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.45); }}
    .badge-short {{ background: rgba(244, 63, 94, 0.18); color: #fda4af; border: 1px solid rgba(244, 63, 94, 0.45); }}
    .bucket-pill {{ color: var(--muted); font-size: 0.78rem; margin-left: 6px; }}
    .rr-box {{ text-align: right; background: rgba(15, 23, 42, 0.7); padding: 8px 12px; border-radius: 10px; border: 1px solid var(--border); }}
    .rr-val {{ font-size: 1.15rem; font-weight: 800; color: var(--accent); }}
    .rr-lbl {{ font-size: 0.7rem; color: var(--muted); }}

    .plain-box {{
      background: rgba(56, 189, 248, 0.08); border-left: 3px solid var(--accent);
      padding: 10px 12px; border-radius: 8px;
    }}
    .plain-title {{ font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--accent); font-weight: 700; margin-bottom: 4px; }}
    .plain-box p {{ margin: 0; font-size: 0.9rem; color: #e2e8f0; }}

    .ladder-svg, .chart-svg {{ width: 100%; height: auto; display: block; }}
    .metrics-grid {{
      display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;
      background: rgba(15, 23, 42, 0.55); border-radius: 10px; padding: 10px 12px;
    }}
    .m-lbl {{ display: block; font-size: 0.72rem; color: var(--muted); }}
    .drivers, .counter, .risk-flag {{ font-size: 0.85rem; color: #cbd5e1; }}
    .risk-flag {{
      background: rgba(245, 158, 11, 0.12); border: 1px solid rgba(245, 158, 11, 0.35);
      color: #fde68a; padding: 8px 10px; border-radius: 8px;
    }}
    .options-box {{
      background: rgba(15, 23, 42, 0.65); border: 1px solid var(--border);
      border-radius: 10px; padding: 9px 12px; font-size: 0.82rem; color: #cbd5e1;
    }}
    .opt-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 4px; }}
    .opt-title {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); font-weight: 700; }}
    .opt-pill {{ padding: 2px 8px; border-radius: 999px; font-size: 0.7rem; font-weight: 700; }}
    .opt-bull {{ background: rgba(16, 185, 129, 0.16); color: #6ee7b7; }}
    .opt-bear {{ background: rgba(244, 63, 94, 0.16); color: #fda4af; }}
    .opt-neut {{ background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }}
    .opt-top {{ margin-top: 4px; color: var(--accent); font-size: 0.78rem; }}
    .playbook-box {{
      background: rgba(16, 185, 129, 0.06); border: 1px solid rgba(56, 189, 248, 0.35);
      border-radius: 10px; padding: 10px 12px; font-size: 0.82rem; color: #e2e8f0;
    }}
    .pb-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 6px; }}
    .pb-title {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--accent); font-weight: 700; }}
    .pb-veh {{ font-size: 0.74rem; color: #fcd34d; font-weight: 600; }}
    .pb-strikes {{
      display: inline-block; background: rgba(56, 189, 248, 0.14); color: #7dd3fc;
      padding: 3px 8px; border-radius: 6px; font-weight: 700; font-size: 0.78rem; margin-bottom: 6px;
    }}
    .pb-steps {{ margin: 4px 0 0; padding-left: 16px; display: flex; flex-direction: column; gap: 4px; color: #cbd5e1; }}
    .sec-links {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .sec-link {{
      color: var(--accent); font-size: 0.8rem; text-decoration: none;
      border: 1px solid rgba(56, 189, 248, 0.35); padding: 3px 9px; border-radius: 6px;
    }}
    .empty-card {{
      background: var(--panel); border: 1px dashed var(--border); border-radius: 14px;
      padding: 18px; color: var(--muted); font-size: 0.9rem;
    }}

    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.86rem; }}
    th, td {{ padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; }}
    th {{ color: var(--muted); font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .verdict {{ padding: 2px 8px; border-radius: 6px; font-weight: 700; font-size: 0.75rem; }}
    .verdict-ok {{ background: rgba(16, 185, 129, 0.18); color: #6ee7b7; }}
    .verdict-bad {{ background: rgba(244, 63, 94, 0.18); color: #fda4af; }}
    .verdict-wait {{ background: rgba(148, 163, 184, 0.18); color: #cbd5e1; }}
    .muted {{ color: var(--muted); margin: 0; font-size: 0.9rem; }}
    .rej-list {{ margin: 0; padding-left: 18px; color: var(--muted); font-size: 0.86rem; columns: 2; }}
    footer {{ margin-top: 34px; color: var(--muted); font-size: 0.8rem; text-align: center; }}
    .banner {{
      background: rgba(245, 158, 11, 0.14); border: 1px solid rgba(245, 158, 11, 0.5); color: #fde68a;
      padding: 12px 14px; border-radius: 10px; margin-bottom: 16px; font-weight: 600;
    }}
    .banner[hidden] {{ display: none; }}
    .checks {{ border-radius: 10px; padding: 8px 12px; margin-bottom: 16px; font-size: 0.85rem; }}
    .checks ul {{ margin: 4px 0 0; padding-left: 18px; }}
    .checks-ok {{ color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }}
    .checks-bad {{ color: #fda4af; border: 1px solid rgba(244, 63, 94, 0.45); background: rgba(244, 63, 94, 0.08); }}
    .status-strip {{ margin-top: 26px; font-size: 0.82rem; color: #cbd5e1; border-top: 1px solid var(--border); padding-top: 12px; }}
    .summary p {{ margin: 0 0 8px; font-size: 0.92rem; color: #e2e8f0; }}
    .sc-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr)); gap: 16px; }}
    .sc-bucket h3 {{ margin: 0 0 6px; font-size: 1rem; color: var(--accent); }}
    .sc-line {{ font-size: 0.85rem; margin-bottom: 6px; color: #cbd5e1; }}
    .port-kpi-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px; margin-bottom: 14px; }}
    .port-kpi {{ background: #0f172a; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }}
    .port-kpi-val {{ font-size: 1.15rem; font-weight: 800; margin-top: 2px; }}
    .port-alerts {{ display: flex; flex-direction: column; gap: 8px; margin-bottom: 14px; }}
    .port-alert {{
      background: rgba(245, 158, 11, 0.12); border-left: 3px solid var(--warn);
      padding: 8px 12px; border-radius: 6px; font-size: 0.86rem; color: #fde68a;
    }}
    .port-plan {{ display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }}
    .port-subhead {{ margin: 12px 0 4px; font-size: 0.96rem; color: var(--accent); }}
    .port-item {{ font-size: 0.88rem; color: #e2e8f0; padding-left: 10px; border-left: 2px solid var(--border); }}
    .port-details {{ margin-top: 14px; background: #0f172a; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }}
    .port-details summary {{ cursor: pointer; font-weight: 700; color: var(--accent); font-size: 0.88rem; }}
  </style>
</head>
<body>
  <div class="wrap" data-run-date="{_esc(run_date)}">
    <header>
      <div>
        <h1>{_esc(_friendly_date(run_date))}</h1>
        <div class="subtitle">Equity Pulse brief · research only</div>
        {date_links}
        {tos_strip}
      </div>
      {"" if ctx.get("only_banner") else f'<span class="mood-pill {mood_cls}">{mood_tag}</span>'}
    </header>

    {_banners_html(ctx, run_date)}
    {_checks_html(ctx)}

    {main_html}

    {_status_html(ctx)}

    <footer>
      Research only. Not advice; nothing here places a trade.
    </footer>
  </div>

  <script>
    function filterCards(side, btn) {{
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('.card').forEach(el => {{
        el.style.display = (side === 'ALL' || el.dataset.side === side) ? 'flex' : 'none';
      }});
    }}
    {STALE_JS}
  </script>
  <script>{DATE_NAV_JS}</script>
</body>
</html>
"""


def write_report_dashboard(
    report_path: Path,
    candidates_path: Path | None = None,
    output_dir: Path = REPORTS_DIR,
    ctx: dict[str, Any] | None = None,
    portfolio_path: Path | None = None,
) -> tuple[Path, Path]:
    """Write `reports/YYYY-MM-DD.html` and update `reports/index.html` to the latest dashboard."""
    rep_path = Path(report_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    report_text = rep_path.read_text(encoding="utf-8")
    candidates_payload: dict[str, Any] | None = None
    if candidates_path and Path(candidates_path).exists():
        candidates_payload = json.loads(Path(candidates_path).read_text(encoding="utf-8"))
    portfolio_payload: dict[str, Any] | None = None
    if portfolio_path and Path(portfolio_path).exists():
        portfolio_payload = json.loads(Path(portfolio_path).read_text(encoding="utf-8"))

    run_date = rep_path.stem
    existing_dates = sorted(
        {p.stem for p in out_dir.glob("????-??-??.html")} | {run_date}
    )
    tos_exports: dict[str, str] = {}
    wl_name = f"tos_watchlist_{run_date}.csv"
    ts_name = f"tos_levels_{run_date}.ts"
    if (out_dir / wl_name).exists():
        tos_exports["watchlist"] = wl_name
    if (out_dir / ts_name).exists():
        tos_exports["thinkscript"] = ts_name
    html_doc = render_report_html(
        report_text,
        candidates_payload,
        available_dates=existing_dates,
        ctx=ctx,
        portfolio_payload=portfolio_payload,
        tos_exports=tos_exports or None,
    )
    return write_html_pages(html_doc, run_date, out_dir)


def write_html_pages(html_doc: str, run_date: str, output_dir: Path) -> tuple[Path, Path]:
    """Write one rendered document as `<run_date>.html` and as `index.html` in `output_dir`."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dated_html = out_dir / f"{run_date}.html"
    index_html = out_dir / "index.html"
    for page in (dated_html, index_html):  # write then swap: a run stopped mid-write never leaves a half page
        tmp = page.with_name(page.name + ".tmp")
        tmp.write_text(html_doc, encoding="utf-8")
        os.replace(tmp, page)
    write_dates_file(out_dir)
    return dated_html, index_html


def write_dates_file(output_dir: Path) -> Path:
    """Rewrite the shared date list from the dated pages present, so every page's date bar is current."""
    out_dir = Path(output_dir)
    target = out_dir / DATES_FILE_NAME
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(dates_doc([p.stem for p in out_dir.glob("????-??-??.html")]), encoding="utf-8")
    os.replace(tmp, target)
    return target
