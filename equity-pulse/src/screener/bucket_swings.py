"""Bucket 2 (2-8w): Multi-Week Catalyst & Positioning Swings (Insider Clusters / Short-FTD)."""

from __future__ import annotations

from typing import Any

from src.config import UniverseConfig
from src.ingest.options_flow import build_options_playbook
from src.screener.context import candidate_context
from src.screener.levels import build_levels


def _num2(x: float | None) -> str:
    """Two decimals, or N/A when the ratio has no denominator (e.g. no call volume at all)."""
    return f"{x:.2f}" if x is not None else "N/A"


def _build_swing_levels(direction: str, close: float, atr14: float | None, min_rr: float = 2.0,
                        market: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Bucket 2 levels: risk 2 ATR (floor 5% of price, cap 15%), structure-anchored target (levels.py)."""
    atr = atr14 if atr14 and atr14 > 0 else max(close * 0.035, 0.15)
    return build_levels(direction, close, max(2.0 * atr, close * 0.05), 2, market, min_rr, entry_band=0.015)


def score_bucket_2(record: dict[str, Any], cfg: UniverseConfig) -> list[dict[str, Any]]:
    """Score a ticker for Bucket 2 (2-8w) Long or Short swing setups."""
    market = record.get("market", {})
    sec = record.get("sec", {})
    short_info = record.get("short_interest", {})
    ats_info = record.get("ats_footprint") or {}
    earnings = record.get("earnings", {})
    options_flow = record.get("options_flow") or {}
    ctx = candidate_context(record)

    ticker = str(record["ticker"]).upper()
    close = market.get("close")
    ema20 = market.get("ema20")
    sma50 = market.get("sma50")
    mcap = market.get("market_cap") or 0.0
    is_micro_cap = cfg.min_market_cap <= mcap <= cfg.micro_cap_upper

    days_to_earnings = earnings.get("days_to_earnings")
    if days_to_earnings is None:
        days_to_earnings = market.get("days_to_earnings")
    eps_rev = str(earnings.get("eps_revision_direction", "UNKNOWN")).upper()
    is_pead = bool(earnings.get("is_pead", False))

    # Safeguard: require days_to_earnings >= 7 unless explicitly targeting PEAD
    if days_to_earnings is not None and 0 <= days_to_earnings < 7 and not is_pead:
        return []

    form4_txs = sec.get("form4_transactions", [])

    # Qualifying discretionary open-market non-10b5-1 insider buys by officers/directors
    buys = [
        tx for tx in form4_txs
        if tx.get("transaction_code") == "P"
        and not tx.get("is_10b5_1")
        and not tx.get("is_tax_withholding")
        and tx.get("is_discretionary", True)
        and (tx.get("is_officer") or tx.get("is_director"))
    ]
    unique_buyers = {tx.get("insider_name") for tx in buys}
    total_buy_usd = sum(float(tx.get("value_usd", 0.0)) for tx in buys)
    insider_cluster_long = len(unique_buyers) >= 2 and total_buy_usd >= 100_000.0

    # Short squeeze setup: FINRA short-vol ratio > 50% + elevated FTDs + reclaim of 20d EMA + upward revisions
    short_ratio = short_info.get("latest_short_vol_ratio") or 0.0
    ftd_spike = bool(short_info.get("ftd_spike"))
    reclaim_ema20 = bool(ema20 is not None and close > ema20 and market.get("prev_close_below_ema20"))
    squeeze_long = short_ratio > 0.50 and ftd_spike and reclaim_ema20 and eps_rev in {"UP", "UNKNOWN"}

    # Unusual bullish options flow swing: liquid chain + unusual call flow + above 20d EMA + active volume
    rvol = market.get("rvol_20d") or 0.0
    options_flow_long = bool(
        options_flow.get("unusual_call_flow")
        and options_flow.get("options_liquid")
        and ema20 is not None
        and close > ema20
        and rvol >= 1.2
        and eps_rev in {"UP", "UNKNOWN"}
    )

    candidates: list[dict[str, Any]] = []
    warnings: list[str] = []
    if days_to_earnings is not None:
        warnings.append(f"Days to earnings: {days_to_earnings}")
    else:
        warnings.append(f"Earnings date unknown ({ctx['data_gaps'].get('earnings_date', 'no calendar read')}).")
    if eps_rev == "UNKNOWN":
        # The revisions gate still lets UNKNOWN through (unchanged); the card must say it was not checked.
        warnings.append(
            f"Estimate revisions unknown ({ctx['data_gaps'].get('eps_revision', 'no source read')}): "
            "this setup passed the revisions check without that data."
        )

    if insider_cluster_long or squeeze_long or options_flow_long:
        score = 65.0
        reasons: list[str] = []
        long_warnings = list(warnings)
        if insider_cluster_long:
            score += min(20.0, 10.0 + len(unique_buyers) * 3.0)
            reasons.append(f"Insider cluster: {len(unique_buyers)} buyers totaling ${total_buy_usd:,.0f} (non-10b5-1)")
        if squeeze_long:
            score += 15.0
            reasons.append(f"Short/FTD squeeze setup: FINRA short-vol {short_ratio * 100:.1f}%, elevated FTDs, 20d EMA reclaim")
        if options_flow_long or options_flow.get("unusual_call_flow"):
            score += 10.0
            pc = options_flow.get("put_call_volume_ratio")
            voi = options_flow.get("call_vol_to_oi")
            iv = options_flow.get("atm_iv")
            reasons.append(
                f"Unusual bullish options flow: P/C vol {_num2(pc)}, Call Vol/OI {_num2(voi)}x"
                + (f", ATM IV {iv * 100:.1f}%" if iv is not None else "")
            )
        if options_flow.get("unusual_put_flow"):
            long_warnings.append("BEARISH OPTIONS FLOW DIVERGENCE: Elevated put volume vs OI.")
        if ats_info.get("ats_accumulation_spike"):
            score += 6.0
            reasons.append(f"FINRA ATS dark-pool accumulation ({ats_info.get('summary')})")

        levels = _build_swing_levels("LONG", close, market.get("atr14"), cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            playbook = build_options_playbook(
                "LONG",
                "2-8w",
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
                    "bucket": 2,
                    "horizon": "2-8w",
                    "direction": "LONG",
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(market.get("rvol_20d") or 0.0, 2),
                    "is_micro_cap": is_micro_cap,
                    "days_to_earnings": days_to_earnings,
                    "reasons": reasons,
                    "warnings": long_warnings,
                    "sec_urls": sec.get("sec_urls", []),
                    "metrics": market,
                    "short_interest": short_info,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    **ctx,
                    **levels,
                }
            )

    # --- SHORT: Discretionary Officer Distribution (excludes 10b5-1 & tax-cover sales) + Trend Roll ---
    officer_sales = [
        tx for tx in form4_txs
        if tx.get("transaction_code") == "S"
        and tx.get("is_officer")
        and not tx.get("is_10b5_1")
        and not tx.get("is_tax_withholding")
        and tx.get("is_discretionary", True)
    ]
    unique_sellers = {tx.get("insider_name") for tx in officer_sales}
    below_sma50_lh = bool(sma50 is not None and close < sma50 and market.get("has_lower_high_under_sma50"))
    rising_short = bool(short_info.get("rising_short_trend"))

    insider_dist_short = len(unique_sellers) >= 3 and below_sma50_lh and rising_short and eps_rev in {"DOWN", "UNKNOWN"}
    options_flow_short = bool(
        options_flow.get("unusual_put_flow")
        and options_flow.get("options_liquid")
        and below_sma50_lh
        and eps_rev in {"DOWN", "UNKNOWN"}
    )

    if insider_dist_short or options_flow_short:
        score = 68.0
        reasons = []
        short_warnings = list(warnings)
        if insider_dist_short:
            score += min(len(unique_sellers) * 3.0, 15.0)
            reasons.extend(
                [
                    f"Officer distribution: {len(unique_sellers)} officers selling",
                    "Lower high below 50d SMA",
                    f"Rising FINRA short-vol trend (5d {short_info.get('short_vol_ratio_5d')} > 20d {short_info.get('short_vol_ratio_20d')})",
                ]
            )
        if options_flow_short or options_flow.get("unusual_put_flow"):
            score += 10.0
            pc = options_flow.get("put_call_volume_ratio")
            voi = options_flow.get("put_vol_to_oi")
            iv = options_flow.get("atm_iv")
            if not insider_dist_short:
                reasons.append("Lower high below 50d SMA")
            reasons.append(
                f"Unusual bearish options flow: P/C vol {_num2(pc)}, Put Vol/OI {_num2(voi)}x"
                + (f", ATM IV {iv * 100:.1f}%" if iv is not None else "")
            )
        if options_flow.get("unusual_call_flow"):
            short_warnings.append("BULLISH CALL FLOW SQUEEZE RISK: Elevated call volume vs OI.")
        if ats_info.get("ats_accumulation_spike"):
            short_warnings.append(
                f"DARK-POOL ACCUMULATION CONFLICT: FINRA ATS spike ({ats_info.get('summary')})."
            )

        levels = _build_swing_levels("SHORT", close, market.get("atr14"), cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            playbook = build_options_playbook(
                "SHORT",
                "2-8w",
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
                    "bucket": 2,
                    "horizon": "2-8w",
                    "direction": "SHORT",
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(market.get("rvol_20d") or 0.0, 2),
                    "is_micro_cap": is_micro_cap,
                    "days_to_earnings": days_to_earnings,
                    "reasons": reasons,
                    "warnings": short_warnings,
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
