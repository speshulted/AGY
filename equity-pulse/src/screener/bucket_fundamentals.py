"""Bucket 3 (1-6m+): Fundamental Value Longs & Forensic Red-Flag Shorts."""

from __future__ import annotations

from typing import Any

from src.config import UniverseConfig
from src.ingest.options_flow import build_options_playbook
from src.screener.context import candidate_context
from src.screener.levels import build_levels


def _build_fundamental_levels(direction: str, close: float, min_rr: float = 2.0,
                              market: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Bucket 3 levels: risk 12% of price, structure-anchored target within a 60% move (levels.py)."""
    return build_levels(direction, close, close * 0.12, 3, market, min_rr, entry_band=0.03)


def score_bucket_3(record: dict[str, Any], cfg: UniverseConfig) -> list[dict[str, Any]]:
    """Score a ticker for Bucket 3 (1-6m+) Fundamental Value Long or Forensic Short."""
    market = record.get("market", {})
    sec = record.get("sec", {})
    fund = sec.get("fundamentals", {})
    dilution = sec.get("dilution", {})
    options_flow = record.get("options_flow") or {}
    ctx = candidate_context(record)

    ticker = str(record["ticker"]).upper()
    close = market.get("close")
    mcap = market.get("market_cap") or 0.0
    ev = market.get("enterprise_value") or mcap
    low_52w = market.get("low_52w")
    is_micro_cap = cfg.min_market_cap <= mcap <= cfg.micro_cap_upper

    ttm_growth = fund.get("ttm_revenue_growth")
    qoq_growth = fund.get("qoq_revenue_growth")
    fcf = fund.get("free_cash_flow")
    ocf = fund.get("operating_cash_flow")
    net_income = fund.get("net_income")
    net_debt = fund.get("net_debt")
    ebitda = fund.get("ebitda")
    accrual_ratio = fund.get("accrual_ratio")
    runway_q = fund.get("cash_runway_quarters")
    altman_z = fund.get("altman_z")

    fcf_yield_ev = (fcf / ev) if (fcf is not None and ev and ev > 0) else None
    net_debt_ebitda = (
        (net_debt / ebitda)
        if (net_debt is not None and ebitda is not None and ebitda > 0)
        else (0.0 if net_debt is not None and net_debt <= 0 else None)
    )
    near_52w_low = bool(low_52w is not None and low_52w > 0 and close <= low_52w * 1.25)

    candidates: list[dict[str, Any]] = []

    # --- LONG: Fundamental Investing (Deep Value OR Quality Growth/GARP) ---
    pos_growth = bool(
        ttm_growth is not None and ttm_growth > 0
        and (qoq_growth is None or qoq_growth > 0)
    )
    cash_quality = bool(ocf is not None and net_income is not None and ocf > net_income)
    low_leverage = bool(net_debt_ebitda is not None and net_debt_ebitda < cfg.max_net_debt_ebitda)
    high_fcf_yield = bool(fcf_yield_ev is not None and fcf_yield_ev >= cfg.value_min_fcf_yield_ev)

    sma50 = market.get("sma50")
    sma200 = market.get("sma200")
    healthy_trend = bool(
        (sma50 is not None and close > sma50)
        or (sma200 is not None and close > sma200)
    )
    is_value_long = (
        pos_growth
        and high_fcf_yield
        and cash_quality
        and low_leverage
        and near_52w_low
        and market.get("stabilizing_rs", True)
    )
    is_growth_long = (
        ttm_growth is not None
        and ttm_growth >= cfg.growth_min_ttm_rev_growth
        and fcf is not None
        and fcf > 0
        and cash_quality
        and low_leverage
        and healthy_trend
    )

    if is_value_long or is_growth_long:
        reasons: list[str] = []
        if is_value_long and fcf_yield_ev is not None:
            score = 72.0 + min((fcf_yield_ev - cfg.value_min_fcf_yield_ev) * 200.0, 20.0)
            style = "Value Investing"
            reasons.extend(
                [
                    f"Value Investing: FCF/EV={fcf_yield_ev * 100:.1f}% (>={cfg.value_min_fcf_yield_ev * 100:.0f}%)",
                    f"TTM rev growth={ttm_growth * 100:.1f}%",
                    "OCF > Net Income (high cash conversion)",
                    f"Net Debt/EBITDA={net_debt_ebitda:.2f}x (<{cfg.max_net_debt_ebitda:.1f}x)",
                    "Within 25% of 52w low with stabilizing RS",
                ]
            )
        else:
            score = 70.0 + min((ttm_growth - cfg.growth_min_ttm_rev_growth) * 80.0, 20.0)
            style = "Quality Growth Investing"
            reasons.extend(
                [
                    f"Quality Growth Investing: TTM rev growth={ttm_growth * 100:.1f}% (>={cfg.growth_min_ttm_rev_growth * 100:.0f}%)",
                    f"Positive FCF=${fcf:,.0f}" + (f" (FCF/EV={fcf_yield_ev * 100:.1f}%)" if fcf_yield_ev is not None else ""),
                    "OCF > Net Income (high cash conversion)",
                    f"Net Debt/EBITDA={net_debt_ebitda:.2f}x (<{cfg.max_net_debt_ebitda:.1f}x)",
                    "Healthy trend (above SMA50/SMA200)",
                ]
            )

        long_warnings: list[str] = []
        lazy = sec.get("lazy_prices") or record.get("lazy_prices") or {}
        if lazy.get("available") and lazy.get("signal") == "HIGH_CHANGE":
            long_warnings.append(
                f"LAZY PRICES FILING SHIFT: {lazy.get('summary')} — verify Risk Factors and MD&A wording changes."
            )
        if options_flow.get("unusual_call_flow"):
            reasons.append(
                f"Options flow confirmation: bullish call flow (P/C vol {options_flow.get('put_call_volume_ratio')})"
            )
        if options_flow.get("unusual_put_flow"):
            long_warnings.append(
                f"BEARISH OPTIONS FLOW DIVERGENCE: elevated put flow (P/C vol {options_flow.get('put_call_volume_ratio')})."
            )

        levels = _build_fundamental_levels("LONG", close, cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            playbook = build_options_playbook(
                "LONG",
                "1-6m+",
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
                    "bucket": 3,
                    "horizon": "1-6m+",
                    "direction": "LONG",
                    "strategy_style": style,
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(market.get("rvol_20d") or 0.0, 2),
                    "is_micro_cap": is_micro_cap,
                    "reasons": reasons,
                    "warnings": long_warnings,
                    "sec_urls": sec.get("sec_urls", []),
                    "fundamentals": fund,
                    "metrics": market,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    **ctx,
                    **levels,
                }
            )

    # --- SHORT: Forensic Red Flags ---
    # Each flag fires only where it fits the company's sector (sec_edgar.forensic_applicability: no Altman Z,
    # accrual or runway flag for banks and insurers; no Altman Z for REITs; no Altman Z or accrual flag for
    # pre-revenue drug developers). A flag that tripped but does not apply is listed in forensic_flags, never hidden.
    applies = ctx["forensic_applicability"]
    raw_flags = {
        "accrual": bool(accrual_ratio is not None and accrual_ratio > 0.08),
        "runway": bool(runway_q is not None and runway_q < 4.0 and dilution.get("has_active_shelf_90d")),
        "altman_z": bool(altman_z is not None and altman_z < 1.8),
    }
    forensic_flags = [
        {"flag": name, "tripped": tripped, "applies": bool(applies[name]),
         "value": {"accrual": accrual_ratio, "runway": runway_q, "altman_z": altman_z}[name],
         "threshold": {"accrual": "> 0.08", "runway": "< 4 quarters with an active shelf", "altman_z": "< 1.8"}[name]}
        for name, tripped in raw_flags.items()
    ]
    high_accruals = raw_flags["accrual"] and applies["accrual"]
    runway_dilution = raw_flags["runway"] and applies["runway"]
    distress = raw_flags["altman_z"] and applies["altman_z"]
    not_applied = [f["flag"] for f in forensic_flags if f["tripped"] and not f["applies"]]

    if high_accruals or runway_dilution or distress:
        score = 65.0
        reasons = []
        warnings: list[str] = []
        if not_applied:
            warnings.append(
                f"Not counted for this sector ({applies['group']}, {applies['basis']}): {', '.join(not_applied)} flag."
            )

        if high_accruals:
            score += 15.0
            reasons.append(f"Accrual divergence: (NI - OCF)/Assets = {accrual_ratio * 100:.1f}% (>8%)")
        if runway_dilution:
            score += 15.0
            liquid = fund.get("liquid_assets")
            reasons.append(
                f"Cash runway {runway_q:.1f} quarters (<4q) with active shelf ({', '.join(dilution.get('recent_forms', []))})"
                + (f"; cash and short-term investments ${liquid:,.0f}" if liquid is not None else "")
            )
        if distress:
            score += 12.0
            reasons.append(f"Balance-sheet distress: Altman Z = {altman_z:.2f} (<1.8)")

        lazy = sec.get("lazy_prices") or record.get("lazy_prices") or {}
        if lazy.get("available") and lazy.get("signal") == "HIGH_CHANGE":
            score += 8.0
            reasons.append(f"Lazy Prices filing shift: {lazy.get('summary')}")

        if dilution.get("has_active_shelf_90d"):
            if dilution.get("baby_shelf_constrained"):
                cap = dilution.get("max_baby_shelf_capacity_usd")
                warnings.append(
                    f"BABY-SHELF CAP (<$75M float): S-3 capped at 1/3 float (~${cap:,.0f} over 12m)."
                    if cap else "BABY-SHELF CAP (<$75M float) limits S-3 issuance to 1/3 float/12m."
                )
            else:
                warnings.append("UNCONSTRAINED S-3 OVERHANG (public float >= $75M).")

        if options_flow.get("unusual_put_flow"):
            reasons.append(
                f"Options flow confirmation: bearish put flow (P/C vol {options_flow.get('put_call_volume_ratio')})"
            )
        if options_flow.get("unusual_call_flow"):
            warnings.append(
                f"BULLISH CALL FLOW SQUEEZE RISK: elevated call flow (P/C vol {options_flow.get('put_call_volume_ratio')})."
            )

        levels = _build_fundamental_levels("SHORT", close, cfg.min_reward_risk_ratio, market=market)
        if levels is not None:  # None: no reachable structure-anchored target at the minimum R:R
            playbook = build_options_playbook(
                "SHORT",
                "1-6m+",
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
                    "bucket": 3,
                    "horizon": "1-6m+",
                    "direction": "SHORT",
                    "score": round(score, 2),
                    "market_cap": mcap,
                    "rvol_20d": round(market.get("rvol_20d") or 0.0, 2),
                    "is_micro_cap": is_micro_cap,
                    "reasons": reasons,
                    "warnings": warnings,
                    "sec_urls": sec.get("sec_urls", []),
                    "fundamentals": fund,
                    "dilution": dilution,
                    "metrics": market,
                    "options_flow": options_flow,
                    "options_playbook": playbook,
                    **ctx,
                    "forensic_flags": forensic_flags,
                    **levels,
                }
            )

    return candidates
