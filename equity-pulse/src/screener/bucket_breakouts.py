"""Bucket 1 (1-5d): Short-Term Breakouts (Long) & Breakdowns (Short)."""

from __future__ import annotations

from typing import Any

from src.config import UniverseConfig
from src.ingest.options_flow import build_options_playbook
from src.screener.context import candidate_context
from src.screener.levels import build_levels


def _build_levels(direction: str, close: float, atr14: float | None, min_rr: float = 2.0,
                  market: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Bucket 1 levels: risk 1.25 ATR (floor 2.5% of price, cap 15%), structure-anchored target (levels.py)."""
    atr = atr14 if atr14 and atr14 > 0 else max(close * 0.03, 0.10)
    return build_levels(direction, close, max(1.25 * atr, close * 0.025), 1, market, min_rr, entry_band=0.01)


def _reaction_phrase(ev: dict[str, Any]) -> str:
    """'an 8-K (2.02) the stock rose 6.2% on' for an event signed by its price reaction."""
    items = ", ".join(i for i in (ev.get("items") or []) if i in ("2.02", "8.01")) or ", ".join(ev.get("items") or [])
    ret = float(ev.get("reaction_return") or 0.0)
    verb = "rose" if ret >= 0 else "fell"
    return f"an 8-K ({items}) the stock {verb} {abs(ret) * 100:.1f}% on"


def _format_options_driver(opt: dict[str, Any], side: str) -> str:
    pc = opt.get("put_call_volume_ratio")
    iv = opt.get("atm_iv")
    pc_s = f"P/C vol {pc:.2f}" if pc is not None else "P/C vol N/A"
    iv_s = f", ATM IV {iv * 100:.1f}%" if iv is not None else ""
    if side == "LONG":
        voi = opt.get("call_vol_to_oi")
        voi_s = f", Call Vol/OI {voi:.2f}x" if voi is not None else ""
        return f"Unusual bullish call flow ({pc_s}{voi_s}{iv_s})"
    voi = opt.get("put_vol_to_oi")
    voi_s = f", Put Vol/OI {voi:.2f}x" if voi is not None else ""
    return f"Unusual bearish put flow ({pc_s}{voi_s}{iv_s})"


def score_bucket_1(record: dict[str, Any], cfg: UniverseConfig) -> list[dict[str, Any]]:
    """Score a ticker for Bucket 1 (1-5d) Long Breakout or Short Breakdown."""
    market = record.get("market", {})
    sec = record.get("sec", {})
    short_info = record.get("short_interest", {})
    ats_info = record.get("ats_footprint") or {}
    options_flow = record.get("options_flow") or {}
    ctx = candidate_context(record)

    ticker = str(record["ticker"]).upper()
    close = market.get("close")
    sma50 = market.get("sma50")
    sma200 = market.get("sma200")
    high_20d = market.get("high_20d")
    high_55d = market.get("high_55d")
    low_20d = market.get("low_20d")
    low_50d = market.get("low_50d")
    rvol = market.get("rvol_20d") or 0.0
    gap_pct = market.get("gap_pct") or 0.0
    atr_ext = market.get("atr_extension")
    mcap = market.get("market_cap") or 0.0
    float_shares = market.get("float_shares")

    is_micro_cap = cfg.min_market_cap <= mcap <= cfg.micro_cap_upper
    dilution = sec.get("dilution", {})
    eight_ks = sec.get("eight_k_events", [])
    # 8-K 2.02 / 8.01 carry no sign of their own; ingest signs them by the stock's move after the filing
    # (sec_edgar.sign_events_by_reaction), so a bad results release followed days later by a gap up is not a long.
    item_pos = [ev for ev in eight_ks if ev.get("sentiment") == "POSITIVE" and ev.get("signed_by") != "reaction"]
    item_neg = [ev for ev in eight_ks if ev.get("sentiment") == "NEGATIVE" and ev.get("signed_by") != "reaction"]
    react_pos = [ev for ev in eight_ks if ev.get("sentiment") == "POSITIVE" and ev.get("signed_by") == "reaction"]
    react_neg = [ev for ev in eight_ks if ev.get("sentiment") == "NEGATIVE" and ev.get("signed_by") == "reaction"]
    has_pos_8k = bool(item_pos or react_pos)
    has_neg_8k = bool(item_neg)
    earnings_down = bool(react_neg)

    candidates: list[dict[str, Any]] = []

    # --- LONG BREAKOUT ---
    breakout_high = bool(
        (high_20d is not None and close > high_20d)
        or (high_55d is not None and close > high_55d)
    )
    catalyst_gap = bool(gap_pct > 0.04 and has_pos_8k)
    trend_aligned = bool(sma50 is not None and sma200 is not None and close > sma50 > sma200)
    extension_ok = bool(atr_ext is None or atr_ext <= 2.5)

    if (breakout_high or catalyst_gap) and rvol >= 2.0 and trend_aligned and extension_ok:
        score = 60.0 + min((rvol - 2.0) * 10.0, 20.0)
        reasons = [f"RVOL20={rvol:.2f}x", "Close > SMA50 > SMA200"]
        warnings: list[str] = []

        if high_55d is not None and close > high_55d:
            score += 10.0
            reasons.append("55d breakout close")
        elif breakout_high:
            score += 6.0
            reasons.append("20d breakout close")
        if catalyst_gap:
            score += 12.0
            reasons.append(f"Gap {gap_pct * 100:.1f}% on positive 8-K" if item_pos
                           else f"Gap {gap_pct * 100:.1f}% with {_reaction_phrase(react_pos[0])}")

        if is_micro_cap and dilution.get("has_active_shelf_90d"):
            score -= 20.0
            warnings.append(
                f"MICRO-CAP DILUTION OVERHANG: Active {', '.join(dilution.get('recent_forms', []))} shelf within 90d."
            )
        if options_flow.get("unusual_call_flow"):
            score += 8.0
            reasons.append(_format_options_driver(options_flow, "LONG"))
        if ats_info.get("ats_accumulation_spike"):
            score += 6.0
            reasons.append(f"FINRA ATS dark-pool accumulation ({ats_info.get('summary')})")
        if options_flow.get("unusual_put_flow"):
            warnings.append(
                f"BEARISH OPTIONS FLOW DIVERGENCE: {_format_options_driver(options_flow, 'SHORT')}."
            )
        if options_flow.get("has_options"):
            spr = options_flow.get("avg_atm_spread_pct")
            if not options_flow.get("options_liquid") and spr is not None and spr > 0.10:
                warnings.append(f"THIN OPTIONS CHAIN: ATM bid-ask spread {spr * 100:.1f}% (>10%); prefer shares over options.")

        levels = _build_levels("LONG", close, market.get("atr14"), cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            gex = options_flow.get("gex") or {}
            cw = gex.get("call_wall")
            if gex.get("available") and cw is not None and close < float(cw) < levels["target_price"]:
                dist = (float(cw) - close) / close
                if dist <= 0.025:
                    warnings.append(
                        f"CALL WALL RESISTANCE: Dealer Call Wall at ${float(cw):.2f} (+{dist * 100:.1f}%) sits directly overhead."
                    )
            playbook = build_options_playbook(
                "LONG",
                "1-5d",
                levels["ref_price"],
                levels["entry_low"],
                levels["entry_high"],
                levels["stop_price"],
                levels["target_price"],
                options_flow,
            )
            candidates.append(
                {
                    "ticker": ticker,
                    "bucket": 1,
                    "horizon": "1-5d",
                    "direction": "LONG",
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(rvol, 2),
                    "is_micro_cap": is_micro_cap,
                    "reasons": reasons,
                    "warnings": warnings,
                    "sec_urls": sec.get("sec_urls", []),
                    "metrics": market,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    **ctx,
                    **levels,
                }
            )

    # --- SHORT BREAKDOWN ---
    breakdown_low = bool(
        (low_20d is not None and close < low_20d)
        or (low_50d is not None and close < low_50d)
    )
    below_sma50 = bool(sma50 is not None and close < sma50)
    neg_catalyst = bool(has_neg_8k or earnings_down or market.get("failed_earnings_reaction"))

    if breakdown_low and rvol >= 2.0 and below_sma50 and neg_catalyst:
        # Micro-cap squeeze trap hard-reject: float < 10M AND short/FTD spike
        short_or_ftd_spike = bool(short_info.get("short_or_ftd_spike"))
        if is_micro_cap and float_shares is not None and float_shares < cfg.min_short_float_shares and short_or_ftd_spike:
            return candidates  # hard-reject micro-cap short squeeze trap

        score = 62.0 + min((rvol - 2.0) * 10.0, 20.0)
        reasons = [f"RVOL20={rvol:.2f}x", "Breakdown below 20d/50d support", "Close < SMA50"]
        warnings = []
        if has_neg_8k:
            score += 10.0
            reasons.append("Negative 8-K filing")
        elif earnings_down:
            score += 8.0
            reasons.append(_reaction_phrase(react_neg[0])[0].upper() + _reaction_phrase(react_neg[0])[1:])
        if market.get("failed_earnings_reaction"):
            score += 8.0
            reasons.append("Failed earnings reaction")
        if float_shares is not None and float_shares < cfg.min_short_float_shares:
            warnings.append(f"Low float ({float_shares:,.0f} shares): monitor borrow & squeeze risk.")
        if options_flow.get("unusual_put_flow"):
            score += 8.0
            reasons.append(_format_options_driver(options_flow, "SHORT"))
        if options_flow.get("unusual_call_flow"):
            warnings.append(
                f"BULLISH CALL FLOW SQUEEZE RISK: {_format_options_driver(options_flow, 'LONG')}."
            )
        if ats_info.get("ats_accumulation_spike"):
            warnings.append(
                f"DARK-POOL ACCUMULATION CONFLICT: FINRA ATS spike ({ats_info.get('summary')})."
            )
        if options_flow.get("has_options"):
            spr = options_flow.get("avg_atm_spread_pct")
            if not options_flow.get("options_liquid") and spr is not None and spr > 0.10:
                warnings.append(f"THIN OPTIONS CHAIN: ATM bid-ask spread {spr * 100:.1f}% (>10%); put/spread slippage high.")

        levels = _build_levels("SHORT", close, market.get("atr14"), cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            gex = options_flow.get("gex") or {}
            pw = gex.get("put_wall")
            if gex.get("available") and pw is not None and levels["target_price"] < float(pw) < close:
                dist = (close - float(pw)) / close
                if dist <= 0.025:
                    warnings.append(
                        f"PUT WALL SUPPORT: Dealer Put Wall at ${float(pw):.2f} (-{dist * 100:.1f}%) sits directly below."
                    )
            playbook = build_options_playbook(
                "SHORT",
                "1-5d",
                levels["ref_price"],
                levels["entry_low"],
                levels["entry_high"],
                levels["stop_price"],
                levels["target_price"],
                options_flow,
            )
            candidates.append(
                {
                    "ticker": ticker,
                    "bucket": 1,
                    "horizon": "1-5d",
                    "direction": "SHORT",
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(rvol, 2),
                    "is_micro_cap": is_micro_cap,
                    "reasons": reasons,
                    "warnings": warnings,
                    "sec_urls": sec.get("sec_urls", []),
                    "metrics": market,
                    "short_interest": short_info,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    **ctx,
                    **levels,
                }
            )

    return candidates
