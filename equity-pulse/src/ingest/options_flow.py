"""Options chain & unusual options flow ingestion via yfinance (strictly research-only)."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import asdict, dataclass, field
from typing import Any

import pandas as pd


@dataclass
class OptionsFlowSummary:
    has_options: bool = False
    expirations_scanned: list[str] = field(default_factory=list)
    nearest_expiry: str | None = None
    nearest_dte: int | None = None
    total_call_volume: int = 0
    total_put_volume: int = 0
    total_call_oi: int = 0
    total_put_oi: int = 0
    put_call_volume_ratio: float | None = None
    put_call_oi_ratio: float | None = None
    call_vol_to_oi: float | None = None
    put_vol_to_oi: float | None = None
    atm_iv: float | None = None
    iv_skew: float | None = None
    avg_atm_spread_pct: float | None = None
    # False when no contract had a live bid (e.g. pulled before the open): spreads and IVs are then unknown,
    # and "not liquid" means "not checked", not "thin".
    quotes_available: bool = False
    options_liquid: bool = False
    unusual_call_flow: bool = False
    unusual_put_flow: bool = False
    flow_bias: str = "NONE"  # "BULLISH" | "BEARISH" | "NEUTRAL" | "NONE"
    top_unusual_contracts: list[dict[str, Any]] = field(default_factory=list)
    chain_quotes: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)
    gex: dict[str, Any] = field(default_factory=dict)
    source: str = "unavailable"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> int:
    f = _safe_float(val)
    return int(round(f)) if f is not None and f > 0 else 0


# Lowest believable at-the-money implied volatility for a listed US stock. Yahoo reports placeholder IVs (a few
# percent) for contracts with no live bid, e.g. before the open; those must read as "unavailable", not as a value.
MIN_PLAUSIBLE_IV = 0.05
MAX_PLAUSIBLE_IV = 5.0
# A swing or position trade (2-8 weeks, months) needs an expiry that outlasts it: the second expiration is the first
# one at least this many days out, not the next weekly.
SWING_MIN_DTE = 30


def _usable_iv(iv: float | None, bid: float | None) -> bool:
    """An IV counts only when the contract has a live bid and the IV is in a believable range."""
    return iv is not None and bid is not None and bid > 0 and MIN_PLAUSIBLE_IV <= iv <= MAX_PLAUSIBLE_IV


def options_unavailable_text(opt: dict[str, Any]) -> str:
    """The plain-words line a card shows when the screen has no options data for a stock."""
    if opt.get("source") == "fetch_failed":
        return "Options data could not be loaded today, so this card has no options read."
    if opt.get("source") == "skipped":
        return "Options data was not checked in this run."
    return "No listed options for this stock."


def _days_to(expiry: str | None, opt: dict[str, Any]) -> int | None:
    """Calendar days from the pull date to `expiry`, using the summary's nearest expiry and its day count."""
    try:
        pulled = dt.date.fromisoformat(str(opt["nearest_expiry"])) - dt.timedelta(days=int(opt["nearest_dte"]))
        return (dt.date.fromisoformat(str(expiry)) - pulled).days
    except (KeyError, TypeError, ValueError):
        return None


def select_target_expirations(
    expirations: list[str] | tuple[str, ...],
    as_of: dt.date,
    max_expirations: int = 2,
    min_dte: int = 7,
    max_dte: int = 60,
) -> list[str]:
    """Pick near-term expirations within min_dte..max_dte: the nearest one (outlasts a 1-5 trading-day hold), then the
    nearest at least SWING_MIN_DTE days out (for 2-8 week and longer ideas), then the next nearest."""
    parsed: list[tuple[int, str]] = []
    for exp in expirations:
        try:
            d = dt.date.fromisoformat(str(exp)[:10])
        except ValueError:
            continue
        dte = (d - as_of).days
        if dte >= 0:
            parsed.append((dte, str(exp)[:10]))

    parsed.sort(key=lambda x: x[0])
    in_range = [(dte, exp) for dte, exp in parsed if min_dte <= dte <= max_dte]
    preferred = [exp for _, exp in in_range[:1]]
    preferred += [exp for dte, exp in in_range if dte >= SWING_MIN_DTE and exp not in preferred][:1]
    preferred += [exp for _, exp in in_range if exp not in preferred]
    if len(preferred) >= max_expirations:
        return preferred[:max_expirations]

    # Backfill with closest available non-expired expirations
    chosen = list(preferred)
    for _, exp in parsed:
        if exp not in chosen:
            chosen.append(exp)
        if len(chosen) >= max_expirations:
            break
    return chosen


def summarize_options_chains(
    spot_price: float | None,
    as_of: dt.date,
    chains: list[tuple[str, pd.DataFrame | None, pd.DataFrame | None]],
    source: str = "yfinance",
) -> OptionsFlowSummary:
    """Deterministically summarize options volume, OI, IV, skew, spreads, and unusual flow."""
    if not chains or not spot_price or spot_price <= 0:
        return OptionsFlowSummary(has_options=False, source="unavailable")

    total_call_vol = 0
    total_put_vol = 0
    total_call_oi = 0
    total_put_oi = 0

    atm_ivs: list[float] = []
    otm_put_ivs: list[float] = []
    otm_call_ivs: list[float] = []
    atm_spreads: list[float] = []
    unusual_contracts: list[dict[str, Any]] = []
    chain_quotes: dict[str, dict[str, list[dict[str, Any]]]] = {}
    scanned_exps: list[str] = []
    live_quotes = False

    for exp_str, calls_df, puts_df in chains:
        has_any = False
        exp_quotes: dict[str, list[dict[str, Any]]] = {"CALL": [], "PUT": []}
        for opt_type, df in (("CALL", calls_df), ("PUT", puts_df)):
            if df is None or df.empty:
                continue
            has_any = True
            for _, row in df.iterrows():
                strike = _safe_float(row.get("strike"))
                vol = _safe_int(row.get("volume"))
                oi = _safe_int(row.get("openInterest"))
                bid = _safe_float(row.get("bid"))
                ask = _safe_float(row.get("ask"))
                last = _safe_float(row.get("lastPrice"))
                iv = _safe_float(row.get("impliedVolatility"))

                if opt_type == "CALL":
                    total_call_vol += vol
                    total_call_oi += oi
                else:
                    total_put_vol += vol
                    total_put_oi += oi

                mid: float | None = None
                if bid is not None and ask is not None and bid > 0 and ask >= bid:
                    mid = (bid + ask) / 2.0
                elif last is not None and last > 0:
                    mid = last

                if strike is not None and strike > 0:
                    moneyness = (strike - spot_price) / spot_price
                    # Save compact near-spot listed strikes (+/- 35%) for deterministic Call/Put blueprints
                    if -0.35 <= moneyness <= 0.35:
                        q_row: dict[str, Any] = {
                            "strike": round(strike, 2),
                            "bid": round(bid, 2) if bid is not None else None,
                            "ask": round(ask, 2) if ask is not None else None,
                            "mid": round(mid, 2) if mid is not None else None,
                            "last": round(last, 2) if last is not None else None,
                            "volume": vol,
                            "open_interest": oi,
                            "iv": round(iv, 4) if iv is not None else None,
                        }
                        for greek in ("delta", "gamma", "theta"):
                            gval = _safe_float(row.get(greek)) if greek in row else None
                            if gval is not None:
                                q_row[greek] = round(gval, 4)
                        exp_quotes[opt_type].append(q_row)
                    # Near-ATM band: within +/- 5% of spot
                    if abs(moneyness) <= 0.05:
                        if _usable_iv(iv, bid):
                            atm_ivs.append(iv)
                        if bid is not None and ask is not None and bid > 0 and ask >= bid and mid and mid > 0:
                            atm_spreads.append((ask - bid) / mid)
                    # OTM skew band: 5%-12% OTM
                    if opt_type == "PUT" and -0.12 <= moneyness <= -0.05 and _usable_iv(iv, bid):
                        otm_put_ivs.append(iv)
                    if opt_type == "CALL" and 0.05 <= moneyness <= 0.12 and _usable_iv(iv, bid):
                        otm_call_ivs.append(iv)
                if bid is not None and bid > 0:
                    live_quotes = True

                # Flag individual unusual contracts (volume >= 100 and Vol/OI >= 1.5)
                vol_oi = vol / max(oi, 1)
                if vol >= 100 and vol_oi >= 1.5 and strike is not None:
                    notional = round(vol * (mid or 0.0) * 100.0, 2)
                    unusual_contracts.append(
                        {
                            "type": opt_type,
                            "expiry": exp_str,
                            "strike": round(strike, 2),
                            "volume": vol,
                            "open_interest": oi,
                            "vol_oi_ratio": round(vol_oi, 2),
                            "implied_volatility": round(iv, 4) if iv is not None else None,
                            "bid": round(bid, 2) if bid is not None else None,
                            "ask": round(ask, 2) if ask is not None else None,
                            "notional_usd": notional,
                        }
                    )
        if has_any:
            scanned_exps.append(exp_str)
            exp_quotes["CALL"].sort(key=lambda x: x["strike"])
            exp_quotes["PUT"].sort(key=lambda x: x["strike"])
            chain_quotes[exp_str] = exp_quotes

    if not scanned_exps:
        return OptionsFlowSummary(has_options=False, source="unavailable")

    nearest_exp = sorted(scanned_exps)[0]
    try:
        nearest_dte: int | None = (dt.date.fromisoformat(nearest_exp) - as_of).days
    except ValueError:
        nearest_dte = None

    pc_vol = round(total_put_vol / total_call_vol, 3) if total_call_vol > 0 else None
    pc_oi = round(total_put_oi / total_call_oi, 3) if total_call_oi > 0 else None
    call_v_oi = round(total_call_vol / total_call_oi, 3) if total_call_oi > 0 else None
    put_v_oi = round(total_put_vol / total_put_oi, 3) if total_put_oi > 0 else None

    atm_iv = round(sum(atm_ivs) / len(atm_ivs), 4) if atm_ivs else None
    iv_skew: float | None = None
    if otm_put_ivs and otm_call_ivs:
        iv_skew = round((sum(otm_put_ivs) / len(otm_put_ivs)) - (sum(otm_call_ivs) / len(otm_call_ivs)), 4)

    avg_spread = round(sum(atm_spreads) / len(atm_spreads), 4) if atm_spreads else None

    total_vol = total_call_vol + total_put_vol
    total_oi = total_call_oi + total_put_oi
    options_liquid = bool(
        total_vol >= 500
        and total_oi >= 1000
        and avg_spread is not None
        and avg_spread <= 0.10
    )

    unusual_call_flow = bool(
        total_call_vol >= 500
        and call_v_oi is not None
        and call_v_oi >= 1.5
        and pc_vol is not None
        and pc_vol <= 0.70
    )
    unusual_put_flow = bool(
        total_put_vol >= 500
        and put_v_oi is not None
        and put_v_oi >= 1.5
        and (pc_vol is None or pc_vol >= 1.30)
    )

    if unusual_call_flow and not unusual_put_flow:
        flow_bias = "BULLISH"
    elif unusual_put_flow and not unusual_call_flow:
        flow_bias = "BEARISH"
    elif pc_vol is not None and total_vol >= 200:
        if pc_vol <= 0.65:
            flow_bias = "BULLISH"
        elif pc_vol >= 1.35:
            flow_bias = "BEARISH"
        else:
            flow_bias = "NEUTRAL"
    else:
        flow_bias = "NEUTRAL"

    # Sort unusual contracts by notional USD then volume
    unusual_contracts.sort(key=lambda c: (c.get("notional_usd", 0.0), c.get("volume", 0)), reverse=True)

    return OptionsFlowSummary(
        has_options=True,
        expirations_scanned=scanned_exps,
        nearest_expiry=nearest_exp,
        nearest_dte=nearest_dte,
        total_call_volume=total_call_vol,
        total_put_volume=total_put_vol,
        total_call_oi=total_call_oi,
        total_put_oi=total_put_oi,
        put_call_volume_ratio=pc_vol,
        put_call_oi_ratio=pc_oi,
        call_vol_to_oi=call_v_oi,
        put_vol_to_oi=put_v_oi,
        atm_iv=atm_iv,
        iv_skew=iv_skew,
        avg_atm_spread_pct=avg_spread,
        quotes_available=live_quotes,
        options_liquid=options_liquid,
        unusual_call_flow=unusual_call_flow,
        unusual_put_flow=unusual_put_flow,
        flow_bias=flow_bias,
        top_unusual_contracts=unusual_contracts[:3],
        chain_quotes=chain_quotes,
        source=source,
    )


def build_options_playbook(
    direction: str,
    horizon: str,
    ref_price: float,
    entry_low: float,
    entry_high: float,
    stop_price: float,
    target_price: float,
    options_flow: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a deterministic, plain-English Call/Put research blueprint from real chain data."""
    side = str(direction).upper()
    opt_type = "CALL" if side == "LONG" else "PUT"
    opt_word = "Call" if side == "LONG" else "Put"
    spread_name = "Bull Call Spread" if side == "LONG" else "Bear Put Spread"
    schwab_spread = "Vertical Call Spread" if side == "LONG" else "Vertical Put Spread"
    move_word = "rises" if side == "LONG" else "falls"
    stop_dir = "below" if side == "LONG" else "above"
    opt = options_flow or {}

    if not opt.get("has_options"):
        share_step = (
            f"Buy stock shares while the price is inside ${entry_low:.2f}–${entry_high:.2f}, using a limit order."
            if side == "LONG"
            else f"Short the stock (sell borrowed shares) while the price is inside ${entry_low:.2f}–${entry_high:.2f}, "
            "using a limit order. Check with your broker that shares can be borrowed first."
        )
        source = opt.get("source")
        if source == "fetch_failed":
            vehicle = "Stock shares (options data could not be loaded today)"
            note = "Options data could not be loaded today, so this plan uses stock shares; options may still exist."
        elif source == "skipped":
            vehicle = "Stock shares (options were not checked in this run)"
            note = "Options were not checked in this run, so this plan uses stock shares; options may still exist."
        else:
            vehicle = "Stock shares only (no listed options)"
            note = "No listed options were found for this stock, so the plan uses stock shares only."
        return {
            "available": False,
            "option_type": opt_type,
            "recommended_vehicle": vehicle,
            "liquidity_note": note,
            "expiry": None,
            "long_strike": None,
            "short_strike": None,
            "steps": [
                f"1. {share_step}",
                f"2. Exit for a loss if the stock closes {stop_dir} ${stop_price:.2f}; take profits near ${target_price:.2f}.",
            ],
        }

    is_liquid = bool(opt.get("options_liquid"))
    avg_spread = opt.get("avg_atm_spread_pct")
    exps = sorted(opt.get("expirations_scanned") or [])
    chosen_exp = (exps[-1] if horizon in {"2-8w", "1-6m+"} and len(exps) > 1 else (exps[0] if exps else opt.get("nearest_expiry")))

    quotes_by_exp = opt.get("chain_quotes") or {}
    contracts: list[dict[str, Any]] = []
    if chosen_exp and chosen_exp in quotes_by_exp:
        contracts = quotes_by_exp[chosen_exp].get(opt_type) or []
    elif quotes_by_exp:
        first_exp = sorted(quotes_by_exp.keys())[0]
        chosen_exp = first_exp
        contracts = quotes_by_exp[first_exp].get(opt_type) or []

    long_leg: dict[str, Any] | None = None
    short_leg: dict[str, Any] | None = None
    if contracts:
        # Closest listed strike to Ref Price for the Buy leg
        long_leg = min(contracts, key=lambda c: abs(float(c["strike"]) - ref_price))
        long_k = float(long_leg["strike"])
        # Closest listed strike to Target Price on the profitable side of long_k for the Sell leg
        if side == "LONG":
            otm = [c for c in contracts if float(c["strike"]) > long_k]
        else:
            otm = [c for c in contracts if float(c["strike"]) < long_k]
        if otm:
            short_leg = min(otm, key=lambda c: abs(float(c["strike"]) - target_price))

    long_strike = float(long_leg["strike"]) if long_leg else None
    short_strike = float(short_leg["strike"]) if short_leg else None
    long_mid = long_leg.get("mid") if long_leg else None
    short_mid = short_leg.get("mid") if short_leg else None

    spread_width = round(abs(short_strike - long_strike), 2) if (long_strike is not None and short_strike is not None) else None
    est_single_cost_usd = round(float(long_mid) * 100.0, 2) if (long_mid is not None and long_mid > 0) else None
    est_spread_debit_per_share: float | None = None
    est_spread_debit_usd: float | None = None
    est_spread_max_profit_usd: float | None = None
    if (
        long_mid is not None
        and short_mid is not None
        and spread_width is not None
        and long_mid > short_mid
        and (long_mid - short_mid) < spread_width
    ):
        net_debit = float(long_mid) - float(short_mid)
        est_spread_debit_per_share = round(net_debit, 2)
        est_spread_debit_usd = round(net_debit * 100.0, 2)
        est_spread_max_profit_usd = round((spread_width - net_debit) * 100.0, 2)

    if is_liquid:
        if horizon == "1-6m+":
            vehicle = f"Stock shares or long-dated {spread_name} (3–6+ months out)"
        else:
            vehicle = f"{spread_name} (or Single Long {opt_word})"
        liquidity_note = (
            f"Options are actively traded with reasonable buy/sell spreads"
            + (f" ({avg_spread * 100:.1f}% average spread)" if avg_spread is not None else "")
            + ". Still use limit orders near the midpoint."
        )
    elif avg_spread is None and not opt.get("quotes_available", True):
        vehicle = f"Stock shares; options only after checking live prices (strict Limit {spread_name})"
        liquidity_note = (
            "Option prices were not being quoted when this data was pulled (before the market opened), "
            "so how easy these options are to trade is unknown. Check the live buy and sell prices first; "
            "stock shares are the simpler choice. Never use a Market Order on an option."
        )
    else:
        spread_detail = f" ({avg_spread * 100:.1f}% buy/sell gap)" if avg_spread is not None else " (light trading volume or wide quotes)"
        vehicle = f"Prefer stock shares; if using options, use a strict Limit {spread_name}"
        liquidity_note = (
            f"Caution: options on this stock are thinly traded{spread_detail}. "
            "Buying or shorting stock shares gives cleaner pricing. If you still place an option trade, never use a Market Order."
        )

    chosen_dte = _days_to(chosen_exp, opt)
    hold_days = {"1-5d": 7, "2-8w": 56}.get(horizon)
    if chosen_exp and horizon == "1-6m+":
        horizon_exp_note = (
            f"The nearest listed expiration here is {chosen_exp}, too soon for a multi-month idea: "
            "pick one 3–6+ months out so time decay does not hurt you."
        )
    elif chosen_exp and chosen_dte is not None:
        horizon_exp_note = f"Pick expiration {chosen_exp} ({chosen_dte} days away)."
        if hold_days is not None and chosen_dte < hold_days:
            horizon_exp_note += (
                " That can end before this idea has fully played out, and an option loses value fast in its last weeks; "
                "a later expiration costs more but gives the move more time."
            )
    elif chosen_exp:
        horizon_exp_note = f"Pick expiration {chosen_exp}."
    else:
        horizon_exp_note = "Pick an expiration at least 3–6 weeks out (or 3–6+ months for multi-month holds)."

    has_spread = (short_strike is not None) or (long_strike is None)
    exp_label = chosen_exp or "the same expiration"
    net_debit_txt = f" (est. ~${est_spread_debit_per_share:.2f} Net Debit)" if est_spread_debit_per_share is not None else ""

    if long_strike is not None and short_strike is not None:
        single_cost_txt = f" (recent midpoint ~${long_mid:.2f}/share, or ~${est_single_cost_usd:,.0f} per 1-contract lot)" if est_single_cost_usd else ""
        spread_cost_txt = (
            f" (estimated net cost ~${est_spread_debit_per_share:.2f}/share, or ~${est_spread_debit_usd:,.0f} per spread, to make up to ~${est_spread_max_profit_usd:,.0f})"
            if (est_spread_debit_per_share is not None and est_spread_debit_usd is not None and est_spread_max_profit_usd is not None)
            else ""
        )
        strike_step = (
            f"Single {opt_word}: Buy to Open the ${long_strike:g} {opt_word}{single_cost_txt}. "
            f"Or for lower cost and less time decay ({spread_name} — 1 combined order in Schwab): open Trade -> Options, "
            f'choose Strategy "Vertical" ({schwab_spread}; requires Options Level 2), set both legs to {exp_label}, '
            f"Buy to Open the ${long_strike:g} {opt_word}, and Sell to Open the ${short_strike:g} {opt_word}{spread_cost_txt}."
        )
    elif long_strike is not None:
        single_cost_txt = f" (recent midpoint ~${long_mid:.2f}/share, or ~${est_single_cost_usd:,.0f} per contract)" if est_single_cost_usd else ""
        strike_step = f"Single {opt_word}: Buy to Open the ${long_strike:g} {opt_word}{single_cost_txt}."
    else:
        strike_step = (
            f"Buy to Open the {opt_word} strike closest to ${ref_price:.2f}. "
            f"To lower cost as a {spread_name} in 1 combined Schwab order, open Trade -> Options, choose Strategy "
            f'"Vertical" ({schwab_spread}; requires Options Level 2), and pair it with Sell to Open the {opt_word} '
            f"strike closest to ${target_price:.2f} using the same expiration."
        )

    if has_spread:
        order_step = (
            f"4. Place a Limit Order: Enter only while the stock trades inside ${entry_low:.2f}–${entry_high:.2f}. "
            f"For a single {opt_word}, set a Limit Order near the live bid/ask midpoint; for a Schwab Vertical spread, "
            f'set Order Type to "Net Debit" (Limit) near the live spread midpoint{net_debit_txt} (never a Market Order).'
        )
        if long_strike is not None and short_strike is not None:
            close_legs_txt = f"Sell to Close the ${long_strike:g} {opt_word} and Buy to Close the ${short_strike:g} {opt_word}"
        else:
            close_legs_txt = f"Sell to Close the long {opt_word} and Buy to Close the short {opt_word}"
        exit_step = (
            f"5. Exit Rules & Sizing: For a single {opt_word}, Sell to Close near ${target_price:.2f} or if the stock closes {stop_dir} ${stop_price:.2f}. "
            f'For a Schwab Vertical spread, close both legs in 1 combined order (Strategy "Vertical": {close_legs_txt}) '
            f'using Order Type "Net Credit" (Limit) to take profits near ${target_price:.2f} (or at 50%–75% of max spread profit), '
            f"or to cut losses if the stock closes {stop_dir} ${stop_price:.2f}. "
            "Size your trade so losing 100% of the option cost stays within your dollar risk limit."
        )
    else:
        order_step = (
            f"4. Place a Limit Order: Enter only while the stock trades inside ${entry_low:.2f}–${entry_high:.2f}. "
            "Set a Limit Order near the middle of the current bid and ask price (never a Market Order)."
        )
        exit_step = (
            f"5. Exit Rules & Sizing: Sell to Close to take profits near ${target_price:.2f}. "
            f"Sell to Close to cut losses if the stock closes {stop_dir} ${stop_price:.2f}. "
            "Size your trade so losing 100% of the option cost stays within your dollar risk limit."
        )

    steps = [
        f"1. Choose Shares vs. Options: {liquidity_note}",
        f"2. Pick Side & Expiration: Because this setup profits when the stock {move_word}, use a {opt_word} ({spread_name} or Long {opt_word}). {horizon_exp_note}",
        f"3. Select Strikes: {strike_step}",
        order_step,
        exit_step,
    ]

    return {
        "available": True,
        "option_type": opt_type,
        "recommended_vehicle": vehicle,
        "liquidity_note": liquidity_note,
        "expiry": chosen_exp,
        "long_strike": long_strike,
        "short_strike": short_strike,
        "long_mid": long_mid,
        "short_mid": short_mid,
        "est_single_cost_usd": est_single_cost_usd,
        "est_spread_debit_per_share": est_spread_debit_per_share,
        "est_spread_debit_usd": est_spread_debit_usd,
        "est_spread_max_profit_usd": est_spread_max_profit_usd,
        "schwab_strategy": schwab_spread if has_spread else f"Single {opt_word}",
        "schwab_entry_order_type": "Net Debit" if has_spread else "Limit",
        "schwab_exit_order_type": "Net Credit" if has_spread else "Limit",
        "steps": steps,
    }


def fetch_options_flow(
    ticker: str,
    spot_price: float | None,
    as_of: dt.date,
    yf_session: Any | None = None,
    max_expirations: int = 2,
    schwab_client: Any | None = None,
    use_schwab: bool = True,
) -> dict[str, Any]:
    """Fetch near-term option chains (live Schwab Market Data when authenticated, else yfinance fallback)."""
    if not spot_price or spot_price <= 0:
        return OptionsFlowSummary().to_dict()

    # Prefer official read-only Schwab Market Data live chains (real bid/ask, IV, Greeks, GEX) when available
    if schwab_client is not None or use_schwab:
        try:
            from src.ingest.schwab_client import SchwabReadOnlyClient, parse_schwab_option_chain, schwab_ready

            client = schwab_client
            if client is None and schwab_ready():
                client = SchwabReadOnlyClient()
            if client is not None:
                to_d = (as_of + dt.timedelta(days=65)).isoformat()
                raw_chain = client.get_option_chain(
                    ticker.upper(),
                    contract_type="ALL",
                    strike_count=24,
                    from_date=as_of.isoformat(),
                    to_date=to_d,
                )
                if raw_chain and (raw_chain.get("callExpDateMap") or raw_chain.get("putExpDateMap")):
                    live_spot, chains, gex = parse_schwab_option_chain(raw_chain, as_of, max_expirations=max_expirations)
                    if chains:
                        summary = summarize_options_chains(live_spot or spot_price, as_of, chains, source="schwab")
                        summary.gex = gex
                        return summary.to_dict()
        except Exception:
            pass  # seamless fallback to yfinance

    try:
        import yfinance as yf

        session = yf_session
        if session is None:
            from src.ingest.market_data import _build_yf_session

            session = _build_yf_session()
        t = yf.Ticker(ticker.upper(), session=session) if session is not None else yf.Ticker(ticker.upper())
        expirations = t.options
        if not expirations:
            return OptionsFlowSummary().to_dict()

        target_exps = select_target_expirations(list(expirations), as_of=as_of, max_expirations=max_expirations)
        chains: list[tuple[str, pd.DataFrame | None, pd.DataFrame | None]] = []
        for exp in target_exps:
            try:
                ch = t.option_chain(exp)
                chains.append((exp, ch.calls, ch.puts))
            except Exception:
                continue

        if not chains:
            return OptionsFlowSummary(source="fetch_failed").to_dict()
        return summarize_options_chains(spot_price, as_of, chains, source="yfinance").to_dict()
    except Exception:
        return OptionsFlowSummary(source="fetch_failed").to_dict()
