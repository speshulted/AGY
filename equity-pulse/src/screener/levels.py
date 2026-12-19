"""Shared entry / stop / target builder for the three screens (fork Part B bug 1).

Before: risk was an uncapped multiple of ATR and the target a fixed 2.2x / 2.5x of risk, so every card's
reward-to-risk was a constant (the 2.0 minimum could never fail). After a crash ATR dwarfs the price, so targets
became unreachable (+66% in 2-8 weeks) or a short's target floored at $0.01.

Now:
1. Risk is capped as a share of price (`max_risk_pct`, default 15%).
2. The target is anchored to chart structure: the nearest structural level (prior highs / lows, 52-week extremes,
   a measured move of the recent 20-day range) that clears the minimum reward-to-risk. When no structural level
   clears it, the minimum target (`min_rr` x risk) is used, marked `target_basis: "minimum"`.
3. A setup is rejected (None) when its target needs a move larger than the bucket's reach (`max_target_move`) or,
   for a short, when the target would sit at or below the price floor (`min_short_target_pct` of the price).
So the reward-to-risk on a card now reflects the chart and the 2.0 check can genuinely fail upstream.
"""

from __future__ import annotations

import math
from typing import Any

# Largest move a target may need, as a share of price, by bucket horizon (1-5d, 2-8w, 1-6m+). Model estimate --
# 2026-12-10: roughly 3-4 typical small-cap ATR moves for 1-5 days, and historical upper deciles for 2-8 week and
# 1-6 month swings; not fitted on our own fills.
MAX_TARGET_MOVE = {1: 0.20, 2: 0.35, 3: 0.60, 4: 0.30}
MAX_RISK_PCT = 0.15
MIN_SHORT_TARGET_PCT = 0.10  # a short target below 10% of the price is a floored, meaningless level


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def structure_levels(direction: str, close: float, market: dict[str, Any]) -> list[tuple[float, str]]:
    """Structural target candidates on the profit side of `close`, nearest first, each with its basis label."""
    hi20, lo20 = _num(market.get("high_20d")), _num(market.get("low_20d"))
    out: list[tuple[float, str]] = []
    if direction == "LONG":
        for key in ("high_20d", "high_55d", "high_52w"):
            v = _num(market.get(key))
            if v and v > close:
                out.append((v, key))
        if hi20 and lo20 and hi20 > lo20:
            out.append((close + (hi20 - lo20), "measured_move_20d"))
        return sorted({round(v, 2): b for v, b in out}.items())
    for key in ("low_20d", "low_50d", "low_52w"):
        v = _num(market.get(key))
        if v and v < close:
            out.append((v, key))
    if hi20 and lo20 and hi20 > lo20:
        mm = close - (hi20 - lo20)
        if mm > 0:
            out.append((mm, "measured_move_20d"))
    return sorted({round(v, 2): b for v, b in out}.items(), reverse=True)


def build_levels(
    direction: str,
    close: float,
    raw_risk: float,
    bucket: int,
    market: dict[str, Any] | None = None,
    min_rr: float = 2.0,
    entry_band: float = 0.01,
    max_risk_pct: float = MAX_RISK_PCT,
    max_target_move: float | None = None,
) -> dict[str, Any] | None:
    """Levels for one setup, or None when the chart cannot carry a reachable target at `min_rr`."""
    if not close or close <= 0:
        return None
    reach = MAX_TARGET_MOVE.get(bucket, 0.35) if max_target_move is None else max_target_move
    risk = min(max(raw_risk, close * 0.005), close * max_risk_pct)
    long_ = direction == "LONG"
    entry_low, entry_high = round(close * (1 - entry_band), 2), round(close * (1 + entry_band), 2)
    # The validator and the ledger measure reward-to-risk from the entry zone's midpoint, so the levels do too.
    mid = (entry_low + entry_high) / 2.0
    stop = round(mid - risk, 2) if long_ else round(mid + risk, 2)
    need = abs(mid - stop) * min_rr  # from the rounded stop, so cents rounding can never push R:R under the minimum

    target, basis = None, "minimum"
    for level, label in structure_levels(direction, mid, market or {}):
        move = (level - mid) if long_ else (mid - level)
        if move + 1e-9 >= need:
            if move <= mid * reach + 1e-9:  # a structural level beyond reach is skipped, not used
                target, basis = level, label
            break
    if target is None:
        # minimum target, rounded away from the price to the cent
        target = math.ceil((mid + need) * 100 - 1e-6) / 100 if long_ else math.floor((mid - need) * 100 + 1e-6) / 100
    move = (target - mid) if long_ else (mid - target)
    if move > mid * reach + 1e-9:
        return None  # even the minimum target is out of reach for this horizon
    if not long_ and target <= mid * MIN_SHORT_TARGET_PCT:
        return None  # floored short target
    target = round(target, 2)
    rr = round(((target - mid) if long_ else (mid - target)) / max(abs(mid - stop), 0.01), 2)
    if rr + 1e-6 < min_rr:  # cents rounding pushed it under
        return None
    return {
        "ref_price": round(close, 2),
        "entry_low": entry_low,
        "entry_high": entry_high,
        "stop_price": stop,
        "target_price": target,
        "reward_risk_ratio": rr,
        "target_basis": basis,
        "risk_capped": raw_risk > close * max_risk_pct,
        "levels_basis": levels_basis(direction, mid, stop, target, basis, raw_risk, close * max_risk_pct, market or {}),
    }


LEVEL_NAMES = {
    "high_20d": "20-day high", "high_55d": "55-day high", "high_52w": "52-week high",
    "low_20d": "20-day low", "low_50d": "50-day low", "low_52w": "52-week low",
    "measured_move_20d": "20-day measured move", "minimum": "minimum reward-to-risk",
    "sma50": "50-day average", "sma200": "200-day average", "ema20": "20-day EMA",
}


def levels_basis(
    direction: str,
    mid: float,
    stop: float,
    target: float,
    basis: str,
    raw_risk: float,
    risk_cap: float,
    market: dict[str, Any],
) -> str:
    """One plain line for the card: how far the stop and target sit (percent and average daily ranges), what the target
    is anchored to, and the chart levels standing between the price and the target (the analyst names them as hazards).
    """
    long_ = direction == "LONG"
    atr = _num(market.get("atr14"))
    stop_pct = abs(mid - stop) / mid * 100
    tgt_pct = abs(target - mid) / mid * 100
    stop_s = f"Stop {stop_pct:.1f}% away" + (f" ({abs(mid - stop) / atr:.2f} x its average daily range)" if atr else "")
    if raw_risk > risk_cap + 1e-9:
        stop_s += (f", capped at {risk_cap / mid * 100:.0f}% of the price (the volatility stop was "
                   f"{raw_risk / mid * 100:.1f}% away, so normal swings can reach it)")
    tgt_s = f"Target {tgt_pct:.1f}% away ({LEVEL_NAMES.get(basis, basis)})"
    lo, hi = (mid, target) if long_ else (target, mid)
    between: dict[float, str] = {}
    for key in ("high_20d", "high_55d", "high_52w", "low_20d", "low_50d", "low_52w", "sma50", "sma200", "ema20"):
        v = _num(market.get(key))
        if v and lo + 0.005 < v < hi - 0.005:
            between.setdefault(round(v, 2), LEVEL_NAMES[key])
    parts = [stop_s, tgt_s]
    if between:
        ordered = sorted(between.items(), key=lambda kv: abs(kv[0] - mid))
        parts.append("Between price and target: " + ", ".join(f"{name} {v:.2f}" for v, name in ordered))
    return " · ".join(parts)
