"""Bucket 4: ETF & Multi-Asset Rotation (Long Trends / Defensive Rotations & Short Breakdowns).

Covers five curated asset categories from config/universe.yaml (`etf_sleeve.universe`):
- Sector, industry & thematic ETFs (XLK, XLE, SMH, ITA, XBI, ...)
- Broad US & international index ETFs (SPY, QQQ, IWM, EFA, EEM, ...)
- Commodities, bonds, REITs & income ETFs (GLD, SLV, TLT, HYG, VNQ, SGOV, ...)
- Spot crypto ETFs (IBIT, FBTC, ETHA)
- Tactical leveraged / inverse ETFs (TQQQ, SQQQ, SOXL, SOXS, ...) — STRICTLY 1-5d horizon only,
  mandatory daily-reset decay warning, never recommended as multi-week holds, and never shorted.
"""

from __future__ import annotations

from typing import Any

from src.config import UniverseConfig
from src.ingest.options_flow import build_options_playbook
from src.screener.levels import build_levels

DEFENSIVE_ETFS = frozenset({"GLD", "IAU", "SLV", "PPLT", "GDX", "GDXJ", "TLT", "IEF", "SHY", "SGOV", "TIP", "XLP", "XLU", "XLV", "DBA"})
INVERSE_TACTICAL_ETFS = frozenset({"SQQQ", "SPXS", "SOXS", "TZA", "TBT", "UVXY"})

CATEGORY_LABELS = {
    "sector_thematic": "Sector / Thematic ETF",
    "broad_international": "Broad / International Index ETF",
    "commodities_bonds_income": "Commodity / Bond / Income ETF",
    "spot_crypto": "Spot Crypto ETF",
    "tactical_leveraged": "Tactical Leveraged / Inverse ETF (1-5d max)",
}


def passes_etf_filter(record: dict[str, Any], cfg: UniverseConfig) -> tuple[bool, str]:
    """Liquidity and blocklist gate for Bucket 4 ETF & multi-asset records."""
    ticker = str(record.get("ticker", "")).upper()
    if not ticker:
        return False, "missing_ticker"
    if ticker in cfg.do_not_trade:
        return False, "blocklisted_do_not_trade"
    market = record.get("market") or {}
    price = market.get("close")
    addv = market.get("avg_dollar_vol_20d")
    if price is None or float(price) < cfg.min_price:
        return False, "below_min_price"
    if addv is None or float(addv) < cfg.etf_min_avg_dollar_vol_20d:
        return False, "below_etf_min_addv"
    return True, "ok"


def _recent_return(recent_ohlc: list[dict[str, Any]] | None) -> float | None:
    bars = [b for b in (recent_ohlc or []) if b.get("close")]
    if len(bars) < 5:
        return None
    first = float(bars[0]["close"])
    last = float(bars[-1]["close"])
    return (last / first - 1.0) if first > 0 else None


def _build_etf_levels(
    direction: str,
    close: float,
    atr14: float | None,
    is_leveraged: bool,
    min_rr: float = 2.0,
    market: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Structure-anchored levels for Bucket 4 ETFs (tighter 1-5d scale for leveraged, 2-8w scale for unleveraged)."""
    if is_leveraged:
        atr = atr14 if atr14 and atr14 > 0 else max(close * 0.03, 0.10)
        return build_levels(
            direction, close, max(1.25 * atr, close * 0.025), 1, market, min_rr, entry_band=0.01, max_target_move=0.25
        )
    atr = atr14 if atr14 and atr14 > 0 else max(close * 0.015, 0.10)
    return build_levels(
        direction, close, max(1.75 * atr, close * 0.02), 4, market, min_rr, entry_band=0.0075, max_target_move=0.30
    )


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


def score_bucket_4(
    record: dict[str, Any],
    cfg: UniverseConfig,
    macro: dict[str, Any] | None = None,
    spy_return: float | None = None,
) -> list[dict[str, Any]]:
    """Score an ETF / multi-asset record for Bucket 4 Long rotation or Short breakdown."""
    market = record.get("market") or {}
    options_flow = record.get("options_flow") or {}
    ticker = str(record["ticker"]).upper()
    close = market.get("close")
    if not close or float(close) <= 0:
        return []
    close = float(close)

    etf_cat = str(record.get("etf_category") or cfg.etf_category_map.get(ticker, "sector_thematic"))
    is_leveraged = bool(record.get("is_leveraged_etf") or etf_cat == "tactical_leveraged")
    is_inverse = ticker in INVERSE_TACTICAL_ETFS
    is_defensive = ticker in DEFENSIVE_ETFS
    choppy = bool((macro or {}).get("choppy_regime", False))

    sma50 = market.get("sma50")
    sma200 = market.get("sma200")
    ema20 = market.get("ema20")
    high_20d = market.get("high_20d")
    high_55d = market.get("high_55d")
    low_20d = market.get("low_20d")
    low_50d = market.get("low_50d")
    rvol = float(market.get("rvol_20d") or 0.0)
    atr_ext = market.get("atr_extension")
    prev_below_ema20 = bool(market.get("prev_close_below_ema20"))

    own_ret = _recent_return(market.get("recent_ohlc"))
    rs_vs_spy = (own_ret - spy_return) if (own_ret is not None and spy_return is not None) else None

    horizon = "1-5d" if is_leveraged else "2-8w"
    horizon_days = 5 if is_leveraged else int(cfg.grading_horizon_days.get(4, 40))
    cat_label = CATEGORY_LABELS.get(etf_cat, "ETF")
    extension_ok = bool(atr_ext is None or atr_ext <= 2.5)

    candidates: list[dict[str, Any]] = []

    # --- LONG ROTATION / BREAKOUT / DEFENSIVE ---
    uptrend = bool(sma50 is not None and sma200 is not None and close > sma50 > sma200)
    above_50d = bool(sma50 is not None and close > sma50)
    above_ema20 = bool(ema20 is not None and close > ema20)
    breakout_20 = bool(high_20d is not None and close > high_20d)
    breakout_55 = bool(high_55d is not None and close > high_55d)
    ema_reclaim = bool(above_ema20 and prev_below_ema20)
    strong_rs = bool(rs_vs_spy is not None and rs_vs_spy >= 0.025)

    long_trigger = False
    if is_leveraged:
        # Tactical 1-5d leveraged/inverse ETFs require clear momentum + volume confirmation
        long_trigger = bool(
            extension_ok
            and above_ema20
            and ((breakout_20 and rvol >= 1.35) or (above_50d and strong_rs and rvol >= 1.2))
        )
    else:
        long_trigger = bool(
            extension_ok
            and (
                (uptrend and (breakout_20 or breakout_55 or ema_reclaim or (strong_rs and rvol >= 1.0)))
                or (choppy and is_defensive and above_50d and above_ema20 and (rs_vs_spy is None or rs_vs_spy >= 0.01))
                or (above_50d and strong_rs and rvol >= 1.25 and (breakout_20 or ema_reclaim))
            )
        )

    if long_trigger:
        score = 62.0
        reasons: list[str] = [f"ETF Rotation ({cat_label})"]
        warnings: list[str] = []

        if uptrend:
            score += 8.0
            reasons.append("Close > SMA50 > SMA200")
        elif above_50d:
            score += 4.0
            reasons.append("Close > SMA50")
        if breakout_55:
            score += 9.0
            reasons.append("55d breakout close")
        elif breakout_20:
            score += 6.0
            reasons.append("20d breakout close")
        if ema_reclaim:
            score += 5.0
            reasons.append("20d EMA reclaim")
        if rs_vs_spy is not None and rs_vs_spy >= 0.01:
            score += min(rs_vs_spy * 120.0, 12.0)
            reasons.append(f"Outperforming SPY by +{rs_vs_spy * 100:.1f}% over recent window")
        if rvol >= 1.2:
            score += min((rvol - 1.0) * 8.0, 10.0)
            reasons.append(f"RVOL20={rvol:.2f}x")
        if choppy and is_defensive:
            score += 10.0
            reasons.append("Defensive Rotation in choppy market")
        if is_leveraged:
            style = "Tactical Inverse Hedge (1-5d)" if is_inverse else "Tactical Leveraged Momentum (1-5d)"
            reasons.append("Tactical leveraged/inverse ETF (1-5d horizon cap)")
            warnings.append(
                "DAILY-RESET LEVERAGED/INVERSE ETF (1-5d TACTICAL ONLY): Compounding decay erodes multi-week holds; "
                "enforce hard stop and exit within 5 trading days."
            )
        elif choppy and is_defensive:
            style = "Defensive ETF Rotation"
        else:
            style = "ETF Trend & Relative Strength Rotation"

        if options_flow.get("unusual_call_flow"):
            score += 6.0
            reasons.append(_format_options_driver(options_flow, "LONG"))
        if options_flow.get("unusual_put_flow"):
            warnings.append(f"BEARISH OPTIONS FLOW DIVERGENCE: {_format_options_driver(options_flow, 'SHORT')}.")

        levels = _build_etf_levels("LONG", close, market.get("atr14"), is_leveraged, cfg.min_reward_risk_ratio, market=market)
        if levels is not None:
            playbook = build_options_playbook(
                "LONG",
                horizon,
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
                    "bucket": 4,
                    "horizon": horizon,
                    "horizon_days": horizon_days,
                    "direction": "LONG",
                    "strategy_style": style,
                    "asset_class": "ETF",
                    "etf_category": etf_cat,
                    "is_leveraged_etf": is_leveraged,
                    "is_defensive_etf": is_defensive,
                    "rs_vs_spy_recent": round(rs_vs_spy, 4) if rs_vs_spy is not None else None,
                    "score": round(score, 2),
                    "market_cap": market.get("market_cap"),
                    "rvol_20d": round(rvol, 2),
                    "is_micro_cap": False,
                    "reasons": reasons,
                    "warnings": warnings,
                    "sec_urls": [],
                    "metrics": market,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    "data_gaps": {},
                    **levels,
                }
            )

    # --- SHORT BREAKDOWN (UNLEVERAGED ETFs ONLY) ---
    if not is_leveraged:
        below_50d = bool(sma50 is not None and close < sma50)
        downtrend = bool(sma50 is not None and sma200 is not None and close < sma50 < sma200)
        breakdown_20 = bool(low_20d is not None and close < low_20d)
        breakdown_50 = bool(low_50d is not None and close < low_50d)
        weak_rs = bool(rs_vs_spy is not None and rs_vs_spy <= -0.025)

        short_trigger = bool(
            below_50d
            and (
                (downtrend and (breakdown_20 or breakdown_50 or (weak_rs and rvol >= 1.1)))
                or ((breakdown_20 or breakdown_50) and weak_rs and rvol >= 1.2)
            )
        )
        if short_trigger:
            score = 62.0
            reasons = [f"ETF Breakdown ({cat_label})"]
            warnings = []
            if downtrend:
                score += 8.0
                reasons.append("Close < SMA50 < SMA200")
            else:
                score += 4.0
                reasons.append("Close < SMA50")
            if breakdown_50:
                score += 9.0
                reasons.append("50d support breakdown")
            elif breakdown_20:
                score += 6.0
                reasons.append("20d support breakdown")
            if rs_vs_spy is not None and rs_vs_spy <= -0.01:
                score += min(abs(rs_vs_spy) * 120.0, 12.0)
                reasons.append(f"Lagging SPY by {rs_vs_spy * 100:.1f}% over recent window")
            if rvol >= 1.2:
                score += min((rvol - 1.0) * 8.0, 10.0)
                reasons.append(f"RVOL20={rvol:.2f}x")
            if choppy:
                score += 5.0
                reasons.append("Aligned with choppy small-cap regime")
            if options_flow.get("unusual_put_flow"):
                score += 6.0
                reasons.append(_format_options_driver(options_flow, "SHORT"))
            if options_flow.get("unusual_call_flow"):
                warnings.append(f"BULLISH CALL FLOW HAZARD: {_format_options_driver(options_flow, 'LONG')}.")

            levels = _build_etf_levels("SHORT", close, market.get("atr14"), False, cfg.min_reward_risk_ratio, market=market)
            if levels is not None:
                playbook = build_options_playbook(
                    "SHORT",
                    horizon,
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
                        "bucket": 4,
                        "horizon": horizon,
                        "horizon_days": horizon_days,
                        "direction": "SHORT",
                        "strategy_style": "ETF Relative Weakness Breakdown",
                        "asset_class": "ETF",
                        "etf_category": etf_cat,
                        "is_leveraged_etf": False,
                        "is_defensive_etf": is_defensive,
                        "rs_vs_spy_recent": round(rs_vs_spy, 4) if rs_vs_spy is not None else None,
                        "score": round(score, 2),
                        "market_cap": market.get("market_cap"),
                        "rvol_20d": round(rvol, 2),
                        "is_micro_cap": False,
                        "reasons": reasons,
                        "warnings": warnings,
                        "sec_urls": [],
                        "metrics": market,
                        "options_flow": options_flow,
                        "options_playbook": playbook,
                        "data_gaps": {},
                        **levels,
                    }
                )

    return candidates
