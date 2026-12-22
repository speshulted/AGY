"""thinkorswim (ToS) read-only exports: Watchlist CSV and thinkScript Chart Levels overlay.

Strictly research-only: generates two local files beside each daily report:
1. `tos_watchlist_YYYY-MM-DD.csv` (and `tos_watchlist_latest.csv`): one ticker per line,
   ordered with today's surviving Equity Pulse setups (Buckets 1-4) first, followed by
   core portfolio holdings (if `portfolio_YYYY-MM-DD.json` exists). Clean symbol-only lines
   so thinkorswim Watchlist Import never misreads headers or notes as tickers.
2. `tos_levels_YYYY-MM-DD.ts` (and `tos_levels_latest.ts`): valid upper-chart thinkScript
   study (`declare upper;`) that detects `GetSymbol()` and plots:
   - For surviving Equity Pulse setups: shaded Entry Zone cloud, Stop Price (red dashed),
     Target Price (cyan dashed), and a color-coded status label.
   - For core portfolio holdings: Average Cost Basis (yellow dotted), Chart Support (red),
     Chart Resistance (green), and the Portfolio Action tag.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from src.config import REPORTS_DIR, UniverseConfig, load_universe_config
from src.validate import CARD_HEADER_RE, PRICE_LINE_RE, level_lines, parse_conviction, validate_report_text

_TICKER_SAFE_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")


def _clean_symbol(sym: Any) -> str | None:
    if not sym:
        return None
    s = str(sym).strip().upper()
    if not s or " " in s or not _TICKER_SAFE_RE.match(s):
        return None
    return s


def _ts_escape(text: str) -> str:
    return str(text).replace('"', "'").replace("\n", " ").strip()


def extract_tos_data(
    report_text: str,
    candidates_payload: dict[str, Any] | None = None,
    portfolio_payload: dict[str, Any] | None = None,
    cfg: UniverseConfig | None = None,
) -> dict[str, Any]:
    """Extract verified surviving setups and core portfolio levels for thinkorswim export."""
    config = cfg or load_universe_config()
    payload = candidates_payload or {}
    run_date = str(payload.get("run_date") or "")
    if not run_date:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", report_text)
        run_date = m.group(1) if m else "latest"

    # Build lookup of candidate horizon/style metadata
    meta_by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
    for bk in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
        for c in (payload.get("buckets") or {}).get(bk) or []:
            t = _clean_symbol(c.get("ticker"))
            if t:
                meta_by_key[(t, str(c.get("direction", "LONG")).upper(), int(c.get("bucket", 1)))] = c

    # Only include validated surviving setups (never rejected, failing, or do_not_trade tickers)
    setups: list[dict[str, Any]] = []
    seen_setup_syms: set[str] = set()
    if payload:
        val = validate_report_text(report_text, payload, cfg=config)
        bad_keys = {(t.upper(), d.upper(), int(b)) for _, t, d, b, _ in val.card_errors}
        for sig in val.parsed_signals:
            sym = _clean_symbol(sig.get("ticker"))
            d = str(sig.get("direction", "LONG")).upper()
            b = int(sig.get("bucket", 1))
            if not sym or sym in config.do_not_trade or sym in seen_setup_syms or (sym, d, b) in bad_keys:
                continue
            meta = meta_by_key.get((sym, d, b)) or {}
            horizon = str(meta.get("horizon") or {1: "1-5d", 2: "2-8w", 3: "1-6m+", 4: "2-8w"}.get(b, ""))
            gex = ((meta.get("options_flow") or {}).get("gex") or {})
            setups.append(
                {
                    "ticker": sym,
                    "direction": d,
                    "bucket": b,
                    "horizon": horizon,
                    "ref_price": float(sig["ref_price"]),
                    "entry_low": float(sig["entry_low"]),
                    "entry_high": float(sig["entry_high"]),
                    "stop_price": float(sig["stop_price"]),
                    "target_price": float(sig["target_price"]),
                    "reward_risk_ratio": float(sig["reward_risk_ratio"]),
                    "conviction": sig.get("conviction"),
                    "call_wall": float(gex["call_wall"]) if gex.get("available") and gex.get("call_wall") is not None else None,
                    "put_wall": float(gex["put_wall"]) if gex.get("available") and gex.get("put_wall") is not None else None,
                }
            )
            seen_setup_syms.add(sym)
    elif report_text:
        matches = list(CARD_HEADER_RE.finditer(report_text))
        for i, m in enumerate(matches):
            d = m.group(1).upper()
            sym = _clean_symbol(m.group(2))
            b = int(m.group(3))
            if not sym or sym in config.do_not_trade or sym in seen_setup_syms:
                continue
            start = m.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(report_text)
            next_h2 = re.search(r"^##\s+", report_text[m.end():end], re.MULTILINE)
            if next_h2:
                end = m.end() + next_h2.start()
            block = report_text[start:end]
            levels = level_lines(block)
            def _f(key: str) -> float | None:
                hit = PRICE_LINE_RE[key].search(levels)
                return float(hit.group(1).replace(",", "")) if hit else None
            ref_p, e_lo, e_hi, stop_p, tgt_p = _f("ref_price"), _f("entry_low"), _f("entry_high"), _f("stop_price"), _f("target_price")
            if e_hi is None:
                e_hi = e_lo
            if None in (ref_p, e_lo, e_hi, stop_p, tgt_p):
                continue
            mid = (e_lo + e_hi) / 2.0
            risk = (mid - stop_p) if d == "LONG" else (stop_p - mid)
            reward = (tgt_p - mid) if d == "LONG" else (mid - tgt_p)
            if risk <= 0 or reward <= 0 or (reward / risk) + 1e-6 < config.min_reward_risk_ratio:
                continue
            conv, _ = parse_conviction(block)
            horizon = {1: "1-5d", 2: "2-8w", 3: "1-6m+", 4: "2-8w"}.get(b, "")
            setups.append(
                {
                    "ticker": sym,
                    "direction": d,
                    "bucket": b,
                    "horizon": horizon,
                    "ref_price": ref_p,
                    "entry_low": e_lo,
                    "entry_high": e_hi,
                    "stop_price": stop_p,
                    "target_price": tgt_p,
                    "reward_risk_ratio": round(reward / risk, 2),
                    "conviction": conv,
                }
            )
            seen_setup_syms.add(sym)

    # Core portfolio holdings (skip delisted/options/non-standard symbols; GOOG allowed in portfolio branch)
    holdings: list[dict[str, Any]] = []
    seen_hold_syms: set[str] = set()
    if portfolio_payload:
        for p in portfolio_payload.get("core_positions") or []:
            if p.get("delisted_or_corp_action") or p.get("is_option"):
                continue
            sym = _clean_symbol(p.get("symbol"))
            if not sym or sym in seen_hold_syms:
                continue
            tech = p.get("technicals") or {}
            holdings.append(
                {
                    "ticker": sym,
                    "avg_cost": float(p["avg_cost"]) if p.get("avg_cost") is not None else None,
                    "live_price": float(p["live_price"]) if p.get("live_price") is not None else None,
                    "support_level": float(tech["support_level"]) if tech.get("support_level") is not None else None,
                    "resistance_level": float(tech["resistance_level"]) if tech.get("resistance_level") is not None else None,
                    "action": str(p.get("preliminary_action") or "HOLD_WATCH").replace("_", " "),
                    "gain_pct": float(p["live_gain_pct"]) if p.get("live_gain_pct") is not None else None,
                }
            )
            seen_hold_syms.add(sym)

    # Watchlist order: setups first, then remaining core holdings
    watchlist: list[str] = [s["ticker"] for s in setups]
    for h in holdings:
        if h["ticker"] not in seen_setup_syms:
            watchlist.append(h["ticker"])

    return {
        "run_date": run_date,
        "setups": setups,
        "holdings": holdings,
        "watchlist": watchlist,
    }


def render_tos_watchlist_csv(data: dict[str, Any]) -> str:
    """Pure symbol-per-line CSV for thinkorswim Watchlist Import (no header words that ToS misreads)."""
    syms = data.get("watchlist") or []
    return ("\n".join(syms) + "\n") if syms else ""


def _ts_cond_chain(entries: list[tuple[str, float]], indent: str = "    ") -> str:
    if not entries:
        return "Double.NaN"
    parts: list[str] = []
    for idx, (sym, val) in enumerate(entries):
        prefix = "if " if idx == 0 else f"\n{indent}else if "
        parts.append(f'{prefix}GetSymbol() == "{sym}" then {val:.2f}')
    parts.append(f"\n{indent}else Double.NaN")
    return "".join(parts)


def render_thinkscript(data: dict[str, Any]) -> str:
    """Generate a ready-to-paste thinkScript upper-chart study plotting Entry Zone, Stop, Target, and Portfolio levels."""
    run_date = _ts_escape(str(data.get("run_date") or "latest"))
    setups = data.get("setups") or []
    setup_syms = {s["ticker"] for s in setups}
    # Only plot portfolio lines when the symbol is not already a new Equity Pulse setup card
    holdings = [h for h in (data.get("holdings") or []) if h["ticker"] not in setup_syms]

    entry_hi = [(s["ticker"], s["entry_high"]) for s in setups]
    entry_lo = [(s["ticker"], s["entry_low"]) for s in setups]
    stop_lv = [(s["ticker"], s["stop_price"]) for s in setups]
    tgt_lv = [(s["ticker"], s["target_price"]) for s in setups]
    call_walls = [(s["ticker"], s["call_wall"]) for s in setups if s.get("call_wall") is not None]
    put_walls = [(s["ticker"], s["put_wall"]) for s in setups if s.get("put_wall") is not None]

    avg_cost = [(h["ticker"], h["avg_cost"]) for h in holdings if h.get("avg_cost") is not None]
    port_sup = [(h["ticker"], h["support_level"]) for h in holdings if h.get("support_level") is not None]
    port_res = [(h["ticker"], h["resistance_level"]) for h in holdings if h.get("resistance_level") is not None]

    lines: list[str] = [
        f"# Equity Pulse thinkScript Chart Overlay — {run_date}",
        "# Strictly research-only. Generated automatically by Equity Pulse.",
        "# How to install in thinkorswim Desktop:",
        "#   Charts -> Studies -> Edit Studies -> Create... -> Name: EquityPulse_Levels -> Paste -> OK.",
        "# Refresh by pasting the newest tos_levels_latest.ts each morning.",
        "",
        "declare upper;",
        "",
        "input showSetupCloud = yes;",
        "input showGexWalls = yes;",
        "input showPortfolioLevels = yes;",
        "input showLabels = yes;",
        "",
        "# --- Surviving Equity Pulse Setups (Buckets 1-4) ---",
        f"plot EP_EntryHigh = {_ts_cond_chain(entry_hi)};",
        f"plot EP_EntryLow  = {_ts_cond_chain(entry_lo)};",
        f"plot EP_Stop      = {_ts_cond_chain(stop_lv)};",
        f"plot EP_Target    = {_ts_cond_chain(tgt_lv)};",
        "",
        "EP_EntryHigh.SetDefaultColor(Color.GREEN);",
        "EP_EntryLow.SetDefaultColor(Color.DARK_GREEN);",
        "EP_Stop.SetDefaultColor(Color.RED);",
        "EP_Stop.SetStyle(Curve.SHORT_DASH);",
        "EP_Stop.SetLineWeight(2);",
        "EP_Target.SetDefaultColor(Color.CYAN);",
        "EP_Target.SetStyle(Curve.SHORT_DASH);",
        "EP_Target.SetLineWeight(2);",
        "",
        "AddCloud(if showSetupCloud then EP_EntryHigh else Double.NaN, if showSetupCloud then EP_EntryLow else Double.NaN, Color.DARK_GREEN, Color.DARK_GREEN);",
        "",
        "# --- Dealer Gamma Walls (Schwab Live Options GEX) ---",
        f"plot EP_CallWall = if showGexWalls then ({_ts_cond_chain(call_walls)}) else Double.NaN;",
        f"plot EP_PutWall  = if showGexWalls then ({_ts_cond_chain(put_walls)}) else Double.NaN;",
        "EP_CallWall.SetDefaultColor(Color.MAGENTA);",
        "EP_CallWall.SetStyle(Curve.POINTS);",
        "EP_PutWall.SetDefaultColor(Color.ORANGE);",
        "EP_PutWall.SetStyle(Curve.POINTS);",
        "",
        "# --- Core Portfolio Holdings Levels (Avg Cost, Support, Resistance) ---",
        f"plot Port_AvgCost    = if showPortfolioLevels then ({_ts_cond_chain(avg_cost)}) else Double.NaN;",
        f"plot Port_Support    = if showPortfolioLevels then ({_ts_cond_chain(port_sup)}) else Double.NaN;",
        f"plot Port_Resistance = if showPortfolioLevels then ({_ts_cond_chain(port_res)}) else Double.NaN;",
        "",
        "Port_AvgCost.SetDefaultColor(Color.YELLOW);",
        "Port_AvgCost.SetStyle(Curve.POINTS);",
        "Port_AvgCost.SetLineWeight(2);",
        "Port_Support.SetDefaultColor(Color.LIGHT_RED);",
        "Port_Support.SetStyle(Curve.LONG_DASH);",
        "Port_Resistance.SetDefaultColor(Color.LIGHT_GREEN);",
        "Port_Resistance.SetStyle(Curve.LONG_DASH);",
        "",
        "# --- Chart Labels ---",
    ]

    for s in setups:
        sym = s["ticker"]
        color = "Color.GREEN" if s["direction"] == "LONG" else "Color.RED"
        conv_s = f" | Conv {s['conviction']}/5" if s.get("conviction") else ""
        lbl = _ts_escape(
            f"EP {run_date} [{s['direction']} B{s['bucket']} {s['horizon']}] "
            f"Entry ${s['entry_low']:.2f}-${s['entry_high']:.2f} | "
            f"Stop ${s['stop_price']:.2f} | Target ${s['target_price']:.2f} "
            f"(R:R {s['reward_risk_ratio']:.2f}){conv_s}"
        )
        lines.append(f'AddLabel(showLabels and GetSymbol() == "{sym}", "{lbl}", {color});')

    for h in holdings:
        sym = h["ticker"]
        act = _ts_escape(h["action"])
        avg_s = f"Avg ${h['avg_cost']:.2f}" if h.get("avg_cost") is not None else "Avg n/a"
        sup_s = f"Sup ${h['support_level']:.2f}" if h.get("support_level") is not None else "Sup n/a"
        res_s = f"Res ${h['resistance_level']:.2f}" if h.get("resistance_level") is not None else "Res n/a"
        pnl_s = f" ({h['gain_pct']:+.1f}%)" if h.get("gain_pct") is not None else ""
        color = (
            "Color.LIGHT_RED"
            if any(w in act for w in ("UNWIND", "CUT", "EXIT", "HARVEST"))
            else ("Color.LIGHT_GREEN" if "PROFIT" in act else "Color.YELLOW")
        )
        lbl = _ts_escape(f"EP PORTFOLIO {run_date} | {act} | {avg_s}{pnl_s} | {sup_s} | {res_s}")
        lines.append(
            f'AddLabel(showLabels and showPortfolioLevels and GetSymbol() == "{sym}", "{lbl}", {color});'
        )

    lines.append("")
    return "\n".join(lines)


def write_tos_exports(
    report_path: Path,
    candidates_path: Path | None = None,
    portfolio_path: Path | None = None,
    output_dir: Path = REPORTS_DIR,
    cfg: UniverseConfig | None = None,
) -> dict[str, Any]:
    """Write dated and `_latest` thinkorswim watchlist CSV and thinkScript overlay files."""
    rep_path = Path(report_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    report_text = rep_path.read_text(encoding="utf-8") if rep_path.exists() else ""
    cand_payload = (
        json.loads(Path(candidates_path).read_text(encoding="utf-8"))
        if candidates_path and Path(candidates_path).exists()
        else None
    )
    port_payload = (
        json.loads(Path(portfolio_path).read_text(encoding="utf-8"))
        if portfolio_path and Path(portfolio_path).exists()
        else None
    )

    data = extract_tos_data(report_text, cand_payload, port_payload, cfg=cfg)
    run_date = data["run_date"] or rep_path.stem

    wl_text = render_tos_watchlist_csv(data)
    ts_text = render_thinkscript(data)

    wl_dated = out_dir / f"tos_watchlist_{run_date}.csv"
    wl_latest = out_dir / "tos_watchlist_latest.csv"
    ts_dated = out_dir / f"tos_levels_{run_date}.ts"
    ts_latest = out_dir / "tos_levels_latest.ts"

    for target, content in ((wl_dated, wl_text), (wl_latest, wl_text), (ts_dated, ts_text), (ts_latest, ts_text)):
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)

    return {
        "run_date": run_date,
        "setups_count": len(data["setups"]),
        "holdings_count": len(data["holdings"]),
        "watchlist_count": len(data["watchlist"]),
        "watchlist_path": str(wl_dated),
        "watchlist_latest_path": str(wl_latest),
        "thinkscript_path": str(ts_dated),
        "thinkscript_latest_path": str(ts_latest),
    }
