"""Portfolio holdings parser, live market refresh, and deterministic risk/tax diagnostics.

Strictly research-only: reads a brokerage positions CSV (e.g., Schwab export), refreshes live OHLCV/options
metrics for core holdings, detects concentration, self-canceling hedges, volatility-decay ETFs, and taxable
account tax-loss harvesting / 30-day wash-sale windows, and outputs a verified JSON snapshot for the daily
Portfolio Analyst and HTML dashboard.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
import re
from pathlib import Path
from typing import Any

from src.config import DATA_DIR, UniverseConfig, load_universe_config
from src.ingest.market_data import MarketSnapshot, fetch_batch_market_snapshots
from src.ingest.options_flow import fetch_options_flow

DEFAULT_CORE_MIN_USD = 1000.0
DEFAULT_CONCENTRATION_PCT = 10.0

_CUSIP_RE = re.compile(r"^[0-9]{9}$|^[0-9A-Z]{9}$")
_LEVERAGED_RE = re.compile(
    r"\b(?:2X|3X|-2X|-3X|ULTRA|LEVERAGED|INVERSE|VIX\s+FUTURES|YIELDMAX|DIREXION|GRANITESHARES|TRADR|PROSHARES\s+ULTRA)\b"
    r"|\bSHORT\s+[A-Z]{1,5}\b",
    re.IGNORECASE,
)
_DELISTED_RE = re.compile(
    r"BANKRUPTCY|MANDATORY\s+MERGER|POSSIBLE\s+FUTURE\s+PAYMENT|LIQUIDAT|DELIST",
    re.IGNORECASE,
)
_MLP_RE = re.compile(r"\bL\s*P\b|\bPARTNERS?\b", re.IGNORECASE)
_INVERSE_TARGET_RE = re.compile(r"(?:(\d)X\s+)?SHORT\s+([A-Z]{1,5})\b", re.IGNORECASE)
_OPTION_SYM_RE = re.compile(r"^([A-Z0-9./-]{1,8})\s+(\d{2}/\d{2}/\d{4})\s+([\d.]+)\s+([CP])$")

# Explicit fallback map for known single-stock inverse ETFs if the description is abbreviated
KNOWN_INVERSE_ETFS: dict[str, tuple[str, float]] = {
    "NVD": ("NVDA", 2.0),
    "NVDQ": ("NVDA", 2.0),
    "NVDS": ("NVDA", 1.5),
    "TSLQ": ("TSLA", 2.0),
    "TSLS": ("TSLA", 1.0),
    "TSLZ": ("TSLA", 2.0),
    "SQQQ": ("QQQ", 3.0),
    "SPXS": ("SPY", 3.0),
    "SOXS": ("SOXX", 3.0),
}


def _parse_money(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = raw.strip().replace("$", "").replace(",", "").replace("%", "")
    if not s or s.upper() in {"N/A", "--", "-"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _is_delisted_symbol(sym: str, desc: str, price: float | None) -> bool:
    s = sym.strip().upper()
    if not s or " " in s or s == "NO NUMBER":
        return True
    if _DELISTED_RE.search(desc):
        return True
    if len(s) == 9 and any(ch.isdigit() for ch in s) and _CUSIP_RE.match(s):
        return True
    if price is None or price <= 0:
        return True
    return False


def _is_adr_or_otc(sym: str, desc: str) -> bool:
    u = sym.upper()
    if re.search(r"\bADR\b|\bORDF\b|\bFSPONSORED\b|\bFUNSPONSORED\b", desc, re.IGNORECASE):
        return True
    if len(u) == 5 and u.endswith(("F", "Y")) and u.isalpha():
        return True
    return False


def parse_positions_csv(path: Path, cfg: UniverseConfig | None = None) -> dict[str, Any]:
    """Parse a brokerage positions CSV export into structured account and holding records."""
    config = cfg or load_universe_config()
    text = Path(path).read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    account_label = ""
    as_of_raw = ""
    header_idx = None
    for idx, ln in enumerate(lines):
        stripped = ln.strip().strip('"')
        if not account_label and stripped.lower().startswith("positions for account"):
            account_label = stripped
            m = re.search(r"as of\s+(.+)$", stripped, re.IGNORECASE)
            if m:
                as_of_raw = m.group(1).strip()
        if ln.lstrip().startswith('"Symbol"') or ln.lstrip().startswith("Symbol,"):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(f"Could not locate 'Symbol' header row in {path}")

    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))

    def _get(row: dict[str, Any], *prefixes: str) -> str:
        for k, v in row.items():
            if not k:
                continue
            kl = k.strip().lower()
            for pref in prefixes:
                if kl == pref or kl.startswith(pref):
                    return (v or "").strip()
        return ""

    holdings: list[dict[str, Any]] = []
    cash_usd = 0.0
    reported_total: dict[str, Any] = {}

    for row in reader:
        sym = _get(row, "symbol").strip()
        if not sym:
            continue
        sym_l = sym.lower()
        if "cash & cash" in sym_l or sym_l == "cash":
            cash_usd = _parse_money(_get(row, "mkt val", "market value")) or 0.0
            continue
        if "positions total" in sym_l or "account total" in sym_l:
            reported_total = {
                "market_value": _parse_money(_get(row, "mkt val", "market value")),
                "day_change_usd": _parse_money(_get(row, "day chng $")),
                "day_change_pct": _parse_money(_get(row, "day chng %")),
                "cost_basis": _parse_money(_get(row, "cost basis")),
                "gain_pct": _parse_money(_get(row, "gain %")),
                "gain_usd": _parse_money(_get(row, "gain $")),
            }
            continue

        desc = _get(row, "description")
        qty = _parse_money(_get(row, "qty")) or 0.0
        price = _parse_money(_get(row, "price"))
        mkt_val = _parse_money(_get(row, "mkt val", "market value"))
        cost_basis = _parse_money(_get(row, "cost basis"))
        gain_usd = _parse_money(_get(row, "gain $"))
        gain_pct = _parse_money(_get(row, "gain %"))
        pct_acct = _parse_money(_get(row, "% of acct"))
        asset_type = _get(row, "asset type") or "Equity"
        reinvest = _get(row, "reinvest?")
        rating = _get(row, "ratings")

        if mkt_val is None and price is not None:
            mkt_val = round(qty * price, 2)
        if gain_usd is None and mkt_val is not None and cost_basis is not None:
            gain_usd = round(mkt_val - cost_basis, 2)
        if gain_pct is None and gain_usd is not None and cost_basis and cost_basis > 0:
            gain_pct = round(gain_usd / cost_basis * 100.0, 2)

        sym_u = sym.upper()
        opt_m = _OPTION_SYM_RE.match(sym_u)
        is_option = ("option" in asset_type.lower()) or bool(opt_m)
        delisted = False if is_option else _is_delisted_symbol(sym, desc, price)
        leveraged = False if is_option else bool(
            _LEVERAGED_RE.search(desc) or sym_u in KNOWN_INVERSE_ETFS or sym_u in {"UVIX", "ULTY", "GUSH", "SPXL"}
        )
        is_etf = (not is_option) and ("etf" in asset_type.lower() or "fund" in asset_type.lower())
        is_mlp = (not is_option) and (not is_etf) and bool(_MLP_RE.search(desc))
        is_adr_otc = False if is_option else _is_adr_or_otc(sym, desc)
        avg_cost = round(cost_basis / qty, 4) if (not is_option and cost_basis is not None and qty > 0) else None
        optionable_contracts = int(qty // 100) if (not is_option and not delisted and not is_adr_otc and qty >= 100) else 0

        rec: dict[str, Any] = {
            "symbol": sym_u,
            "description": desc,
            "asset_type": asset_type,
            "is_etf": is_etf,
            "is_option": is_option,
            "qty": qty,
            "avg_cost": avg_cost,
            "csv_price": price,
            "csv_market_value": round(mkt_val, 2) if mkt_val is not None else 0.0,
            "cost_basis": round(cost_basis, 2) if cost_basis is not None else None,
            "csv_gain_usd": round(gain_usd, 2) if gain_usd is not None else None,
            "csv_gain_pct": round(gain_pct, 2) if gain_pct is not None else None,
            "csv_pct_acct": pct_acct,
            "broker_rating": rating if rating not in {"", "-", "--"} else None,
            "reinvest": reinvest if reinvest not in {"", "N/A"} else None,
            "delisted_or_corp_action": delisted,
            "leveraged_or_decaying": leveraged,
            "is_mlp": is_mlp,
            "is_adr_or_otc": is_adr_otc,
            "in_screen_do_not_trade": (not is_option) and (sym_u in config.do_not_trade),
            "optionable_lot_contracts": optionable_contracts,
        }
        if is_option:
            rec["option_underlying"] = opt_m.group(1) if opt_m else sym_u.split()[0]
            rec["option_expiry"] = opt_m.group(2) if opt_m else None
            rec["option_strike"] = float(opt_m.group(3)) if opt_m else None
            rec["option_right"] = opt_m.group(4) if opt_m else None
            rec["option_side"] = "SHORT" if qty < 0 else "LONG"

        # Merge duplicate split-lot rows (e.g., Schwab splits reinvest=Yes / reinvest=No into two rows for the same ETF)
        existing = next(
            (h for h in holdings if (not is_option) and (not delisted) and h["symbol"] == sym_u and h["asset_type"] == asset_type),
            None,
        )
        if existing is not None:
            existing["qty"] = round(float(existing["qty"]) + qty, 6)
            existing["csv_market_value"] = round(float(existing["csv_market_value"]) + rec["csv_market_value"], 2)
            if existing["cost_basis"] is not None and rec["cost_basis"] is not None:
                existing["cost_basis"] = round(existing["cost_basis"] + rec["cost_basis"], 2)
                existing["csv_gain_usd"] = round(existing["csv_market_value"] - existing["cost_basis"], 2)
                if existing["cost_basis"] > 0:
                    existing["csv_gain_pct"] = round(existing["csv_gain_usd"] / existing["cost_basis"] * 100.0, 2)
            elif existing["cost_basis"] is None and rec["cost_basis"] is None:
                # When Schwab omits cost basis on split lots, it repeats the combined symbol gain on each row.
                if existing["csv_gain_usd"] is None:
                    existing["csv_gain_usd"] = rec["csv_gain_usd"]
                elif rec["csv_gain_usd"] is not None and abs(existing["csv_gain_usd"] - rec["csv_gain_usd"]) > 0.01:
                    existing["csv_gain_usd"] = round(existing["csv_gain_usd"] + rec["csv_gain_usd"], 2)
            else:
                existing["cost_basis"] = existing["cost_basis"] if existing["cost_basis"] is not None else rec["cost_basis"]
            if existing["csv_pct_acct"] is not None and pct_acct is not None:
                existing["csv_pct_acct"] = round(existing["csv_pct_acct"] + pct_acct, 2)
            existing["avg_cost"] = (
                round(existing["cost_basis"] / existing["qty"], 4)
                if (existing["cost_basis"] is not None and existing["qty"] > 0)
                else None
            )
            existing["optionable_lot_contracts"] = (
                int(existing["qty"] // 100)
                if (not existing["delisted_or_corp_action"] and not existing["is_adr_or_otc"] and existing["qty"] >= 100)
                else 0
            )
        else:
            holdings.append(rec)

    return {
        "account_label": account_label,
        "as_of_raw": as_of_raw,
        "cash_usd": round(cash_usd, 2),
        "reported_total": reported_total,
        "holdings": holdings,
    }


def _parse_order_qty(raw: str | None) -> tuple[float | None, str]:
    s = (raw or "").strip()
    if not s:
        return None, "unknown"
    if s.startswith("$"):
        return _parse_money(s), "dollars"
    m = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(shares?|contracts?)?", s, re.IGNORECASE)
    if not m:
        return None, "unknown"
    qty = float(m.group(1).replace(",", ""))
    unit_raw = (m.group(2) or "shares").lower()
    unit = "contracts" if unit_raw.startswith("contract") else "shares"
    return qty, unit


def _parse_order_price_spec(raw: str | None) -> dict[str, Any]:
    s = (raw or "").strip()
    sl = s.lower()
    out: dict[str, Any] = {
        "price_raw": s,
        "order_type": "Other",
        "limit_price": None,
        "stop_price": None,
        "trigger_price": None,
        "trailing_pct": None,
        "is_downside_stop": False,
    }
    if not s:
        return out
    if sl == "market":
        out["order_type"] = "Market"
        return out
    if "trailing stop" in sl:
        out["order_type"] = "Trailing Stop"
        out["is_downside_stop"] = True
        m_pct = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", s)
        if m_pct:
            out["trailing_pct"] = float(m_pct.group(1))
        m_trig = re.search(r"trigger:\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)", s, re.IGNORECASE)
        if m_trig:
            out["trigger_price"] = float(m_trig.group(1).replace(",", ""))
        return out
    if "stop" in sl and "limit" in sl:
        out["order_type"] = "Stop Limit"
        out["is_downside_stop"] = True
        m_stop = re.search(r"stop\s+\$?([0-9][0-9,]*(?:\.[0-9]+)?)", s, re.IGNORECASE)
        m_lim = re.search(r"limit\s+\$?([0-9][0-9,]*(?:\.[0-9]+)?)", s, re.IGNORECASE)
        if m_stop:
            out["stop_price"] = float(m_stop.group(1).replace(",", ""))
            out["trigger_price"] = out["stop_price"]
        if m_lim:
            out["limit_price"] = float(m_lim.group(1).replace(",", ""))
        return out
    if sl.startswith("stop"):
        out["order_type"] = "Stop"
        out["is_downside_stop"] = True
        m_stop = re.search(r"\$?([0-9][0-9,]*(?:\.[0-9]+)?)", s)
        if m_stop:
            out["stop_price"] = float(m_stop.group(1).replace(",", ""))
            out["trigger_price"] = out["stop_price"]
        return out
    if "limit" in sl:
        out["order_type"] = "Limit"
        m_lim = re.search(r"\$?([0-9][0-9,]*(?:\.[0-9]+)?)", s)
        if m_lim:
            out["limit_price"] = float(m_lim.group(1).replace(",", ""))
        return out
    return out


def _parse_schwab_order_date(raw: str | None) -> str | None:
    s = (raw or "").strip()
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if not m:
        return None
    try:
        return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return None


def parse_orders_csv(path: Path) -> dict[str, Any]:
    """Parse a brokerage Order Status CSV export (e.g., Schwab) into open, filled, and canceled orders."""
    text = Path(path).read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    header_idx = None
    for idx, ln in enumerate(lines):
        if ln.lstrip().startswith('"Symbol"') or ln.lstrip().startswith("Symbol,"):
            header_idx = idx
            break
    if header_idx is None:
        raise ValueError(f"Could not locate 'Symbol' header row in orders CSV: {path}")

    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))

    def _get(row: dict[str, Any], *prefixes: str) -> str:
        for k, v in row.items():
            if not k:
                continue
            kl = k.strip().lower()
            for pref in prefixes:
                if kl == pref or kl.startswith(pref):
                    return (v or "").strip()
        return ""

    open_orders: list[dict[str, Any]] = []
    filled_orders: list[dict[str, Any]] = []
    canceled_orders: list[dict[str, Any]] = []

    for row in reader:
        sym = _get(row, "symbol").strip().upper()
        if not sym:
            continue
        status = _get(row, "status").strip()
        action = _get(row, "action").strip()
        qty, qty_unit = _parse_order_qty(_get(row, "quantity"))
        price_spec = _parse_order_price_spec(_get(row, "price"))
        timing = _get(row, "timing").strip()
        fill_price = _parse_money(_get(row, "fill price"))
        placed_at = _get(row, "time and date")
        last_activity_at = _get(row, "last activity date")
        activity_date = _parse_schwab_order_date(last_activity_at) or _parse_schwab_order_date(placed_at)
        rec = {
            "symbol": sym,
            "strategy_name": _get(row, "strategy name") or None,
            "name": _get(row, "name of security"),
            "status": status,
            "action": action,
            "qty": qty,
            "qty_unit": qty_unit,
            **price_spec,
            "timing": timing,
            "fill_price": fill_price,
            "placed_at": placed_at,
            "last_activity_at": last_activity_at,
            "activity_date": activity_date,
            "order_number": _get(row, "order number") or None,
        }
        sl = status.lower()
        if sl == "open":
            open_orders.append(rec)
        elif sl == "filled":
            filled_orders.append(rec)
        elif sl in {"canceled", "cancelled", "expired"}:
            canceled_orders.append(rec)

    return {
        "open_orders": open_orders,
        "filled_orders": filled_orders,
        "canceled_orders": canceled_orders,
    }


def detect_conflicting_pairs(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect inverse/short ETFs held simultaneously against the same underlying stock."""
    by_sym = {p["symbol"]: p for p in positions}
    conflicts: list[dict[str, Any]] = []
    for p in positions:
        sym = p["symbol"]
        target: str | None = None
        leverage = 1.0
        if sym in KNOWN_INVERSE_ETFS:
            target, leverage = KNOWN_INVERSE_ETFS[sym]
        else:
            m = _INVERSE_TARGET_RE.search(p.get("description") or "")
            if m:
                leverage = float(m.group(1) or 1.0)
                target = m.group(2).upper()
        if not target or target not in by_sym:
            continue
        long_pos = by_sym[target]
        long_val = float(long_pos.get("live_market_value") or long_pos.get("csv_market_value") or 0.0)
        short_val = float(p.get("live_market_value") or p.get("csv_market_value") or 0.0)
        if long_val <= 0 or short_val <= 0:
            continue
        effective_short = round(short_val * leverage, 2)
        net_exposure = round(long_val - effective_short, 2)
        offset_pct = round(min(effective_short / long_val, 1.0) * 100.0, 1)
        conflicts.append(
            {
                "long_symbol": target,
                "inverse_symbol": sym,
                "leverage": leverage,
                "long_market_value": round(long_val, 2),
                "inverse_market_value": round(short_val, 2),
                "effective_short_exposure": effective_short,
                "net_exposure_usd": net_exposure,
                "pct_of_long_offset": offset_pct,
                "combined_unrealized_usd": round(
                    float(long_pos.get("live_gain_usd") or 0.0) + float(p.get("live_gain_usd") or 0.0), 2
                ),
                "summary": (
                    f"{sym} ({leverage:g}x short {target}, ${short_val:,.2f}) creates ~${effective_short:,.2f} of short "
                    f"daily exposure against ${long_val:,.2f} long {target}, offsetting {offset_pct:.1f}% of your {target} "
                    f"position (net exposure ${net_exposure:+,.2f}) while losing money to daily compounding decay and fees."
                ),
            }
        )
    return conflicts


def _technical_posture(close: float | None, m: dict[str, Any]) -> dict[str, Any]:
    """Compute trend state and nearest chart support/resistance levels from market snapshot metrics."""
    if not close or close <= 0 or not m:
        return {"trend": "UNKNOWN", "support_level": None, "resistance_level": None}
    sma50 = m.get("sma50")
    sma200 = m.get("sma200")
    ema20 = m.get("ema20")
    atr14 = m.get("atr14")

    if sma50 and sma200:
        if close > sma50 > sma200:
            trend = "UPTREND"
        elif close < sma50 < sma200:
            trend = "DOWNTREND"
        elif close > sma50:
            trend = "RECOVERING"
        else:
            trend = "PULLBACK_IN_UPTREND" if close > sma200 else "WEAK_SIDEWAYS"
    elif sma50:
        trend = "ABOVE_50D" if close > sma50 else "BELOW_50D"
    else:
        trend = "UNKNOWN"

    below = [
        (float(m[k]), label)
        for k, label in (("low_20d", "20-day low"), ("sma50", "50-day avg"), ("low_50d", "50-day low"),
                         ("sma200", "200-day avg"), ("low_52w", "52-week low"))
        if m.get(k) is not None and 0 < float(m[k]) < close * 0.995
    ]
    above = [
        (float(m[k]), label)
        for k, label in (("high_20d", "20-day high"), ("sma50", "50-day avg"), ("high_55d", "55-day high"),
                         ("sma200", "200-day avg"), ("high_52w", "52-week high"))
        if m.get(k) is not None and float(m[k]) > close * 1.005
    ]
    support = max(below, key=lambda x: x[0]) if below else (
        (round(close - 2.0 * float(atr14), 2), "2x ATR below") if atr14 and float(atr14) > 0 else None
    )
    resistance = min(above, key=lambda x: x[0]) if above else None
    hi52 = m.get("high_52w")
    lo52 = m.get("low_52w")

    return {
        "trend": trend,
        "close": round(close, 4),
        "sma50": round(float(sma50), 2) if sma50 else None,
        "sma200": round(float(sma200), 2) if sma200 else None,
        "ema20": round(float(ema20), 2) if ema20 else None,
        "atr14": round(float(atr14), 2) if atr14 else None,
        "rvol_20d": round(float(m["rvol_20d"]), 2) if m.get("rvol_20d") is not None else None,
        "high_20d": round(float(m["high_20d"]), 2) if m.get("high_20d") else None,
        "low_20d": round(float(m["low_20d"]), 2) if m.get("low_20d") else None,
        "high_52w": round(float(hi52), 2) if hi52 else None,
        "low_52w": round(float(lo52), 2) if lo52 else None,
        "dist_from_52w_high_pct": round((close / float(hi52) - 1.0) * 100.0, 1) if hi52 and float(hi52) > 0 else None,
        "dist_from_52w_low_pct": round((close / float(lo52) - 1.0) * 100.0, 1) if lo52 and float(lo52) > 0 else None,
        "days_to_earnings": m.get("days_to_earnings"),
        "support_level": round(support[0], 2) if support else None,
        "support_label": support[1] if support else None,
        "resistance_level": round(resistance[0], 2) if resistance else None,
        "resistance_label": resistance[1] if resistance else None,
    }


def _preliminary_classification(
    pos: dict[str, Any],
    conflict_syms: set[str],
    days_left_tax_year: int,
) -> tuple[str, list[str]]:
    """Assign a deterministic starting action category and plain-English risk flags."""
    flags: list[str] = []
    sym = pos["symbol"]
    gain_usd = pos.get("live_gain_usd")
    gain_pct = pos.get("live_gain_pct")
    weight = pos.get("live_weight_pct") or 0.0
    trend = (pos.get("technicals") or {}).get("trend", "UNKNOWN")

    if sym in conflict_syms:
        flags.append("CONFLICTING_HEDGE: Inverse ETF offsets a long stock you already hold")
    if pos.get("leveraged_or_decaying"):
        flags.append("VOLATILITY_DECAY: Daily-reset leveraged/inverse/VIX product loses value over long holds")
    if weight >= DEFAULT_CONCENTRATION_PCT:
        flags.append(f"CONCENTRATION: {weight:.1f}% of account (above {DEFAULT_CONCENTRATION_PCT:.0f}% single-name threshold)")
    if pos.get("in_screen_do_not_trade"):
        flags.append("PORTFOLIO_ONLY_OVERRIDE: Blocked from new-idea screen, reviewed here by request")
    if pos.get("is_mlp"):
        flags.append("MLP_K1_TAX: Master Limited Partnership issues Schedule K-1 with basis adjustments")
    if pos.get("optionable_lot_contracts", 0) >= 1:
        open_cc = int(pos.get("covered_call_contracts_open") or 0)
        uncovered = int(pos.get("uncovered_lot_contracts", pos["optionable_lot_contracts"]))
        if open_cc > 0:
            flags.append(
                f"OPTIONABLE_LOT: {pos['optionable_lot_contracts']} total lot(s), {open_cc} covered by open short call(s), "
                f"{uncovered} uncovered contract(s) remaining"
            )
        else:
            flags.append(f"OPTIONABLE_LOT: {pos['optionable_lot_contracts']} contract(s) eligible for covered calls/collars")
    if gain_usd is not None and gain_usd <= -500.0 and days_left_tax_year <= 45:
        flags.append(f"TAX_LOSS_HARVEST_WINDOW: ${abs(gain_usd):,.2f} unrealized loss ({days_left_tax_year}d left in tax year)")
    if gain_pct is not None and gain_pct <= -75.0:
        flags.append(f"SEVERE_DRAWDOWN: Down {gain_pct:.1f}% from cost basis")
    if pos.get("screen_overlap"):
        ov = pos["screen_overlap"]
        flags.append(f"TODAY_SCREEN_SIGNAL: Triggered Bucket {ov['bucket']} {ov['direction']} (score {ov['score']})")

    # Deterministic priority action label
    if sym in conflict_syms and pos.get("leveraged_or_decaying"):
        return "UNWIND_CONFLICT", flags
    if pos.get("leveraged_or_decaying"):
        return "CUT_DECAY_BLEED", flags
    if gain_pct is not None and gain_pct <= -50.0 and trend in {"DOWNTREND", "BELOW_50D", "WEAK_SIDEWAYS", "UNKNOWN"}:
        return "TAX_LOSS_HARVEST_OR_EXIT", flags
    if gain_pct is not None and gain_pct >= 15.0:
        return "LOCK_PROFIT_OR_TRAIL", flags
    if weight >= 20.0:
        return "MANAGE_CONCENTRATION_OR_HEDGE", flags
    if gain_usd is not None and gain_usd <= -1500.0 and trend in {"DOWNTREND", "BELOW_50D"}:
        return "TAX_LOSS_HARVEST_OR_TRIM", flags
    if pos.get("optionable_lot_contracts", 0) >= 1 and trend in {"UPTREND", "RECOVERING", "PULLBACK_IN_UPTREND", "ABOVE_50D"}:
        return "HOLD_OR_COVERED_CALL", flags
    return "HOLD_WATCH", flags


def _is_third_friday(d: dt.date) -> bool:
    return d.weekday() == 4 and 15 <= d.day <= 21


def _fetch_monthly_call_chain(
    symbol: str,
    run_day: dt.date,
    days_to_earnings: int | None = None,
) -> tuple[str | None, int | None, bool, list[dict[str, Any]]]:
    """Fetch OTM call quotes from the best standard monthly expiration (20-55 DTE, preferring pre-earnings)."""
    try:
        import yfinance as yf
    except Exception:
        return None, None, False, []
    try:
        from src.ingest.market_data import _build_yf_session

        session = _build_yf_session()
        tk = yf.Ticker(symbol, session=session) if session is not None else yf.Ticker(symbol)
        raw_exps = list(tk.options or [])
    except Exception:
        return None, None, False, []

    candidates: list[tuple[dt.date, int, bool, bool]] = []
    for raw in raw_exps:
        try:
            exp_d = dt.date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        dte = (exp_d - run_day).days
        if 20 <= dte <= 55:
            pre_earn = (days_to_earnings is None) or (dte < days_to_earnings)
            candidates.append((exp_d, dte, _is_third_friday(exp_d), pre_earn))
    if not candidates:
        return None, None, False, []

    # Prefer: (1) pre-earnings, (2) standard monthly (3rd Friday), (3) closest to 30 DTE
    candidates.sort(key=lambda x: (not x[3], not x[2], abs(x[1] - 30)))
    exp_d, dte, is_monthly, _ = candidates[0]
    exp_str = exp_d.isoformat()
    try:
        calls = tk.option_chain(exp_str).calls
    except Exception:
        return exp_str, dte, is_monthly, []

    quotes: list[dict[str, Any]] = []
    for _, row in calls.iterrows():
        def _num(col: str) -> float | None:
            v = row.get(col)
            if v is None:
                return None
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else f
            except (TypeError, ValueError):
                return None

        strike = _num("strike")
        if strike is None or strike <= 0:
            continue
        oi_f = _num("openInterest")
        vol_f = _num("volume")
        quotes.append(
            {
                "strike": round(strike, 2),
                "bid": _num("bid") or 0.0,
                "ask": _num("ask") or 0.0,
                "last": _num("lastPrice") or 0.0,
                "open_interest": int(round(oi_f)) if oi_f and oi_f > 0 else 0,
                "volume": int(round(vol_f)) if vol_f and vol_f > 0 else 0,
                "iv": _num("impliedVolatility"),
            }
        )
    return exp_str, dte, is_monthly, quotes


def evaluate_covered_call_timing(
    pos: dict[str, Any],
    call_quotes: list[dict[str, Any]],
    expiration: str | None,
    dte: int | None,
    is_monthly: bool,
    days_left_tax_year: int,
    taxable: bool,
) -> dict[str, Any]:
    """Deterministically evaluate covered-call timing and pick the best verified OTM contract."""
    px = pos.get("live_price")
    avg_cost = pos.get("avg_cost")
    uncovered = int(pos.get("uncovered_lot_contracts") or 0)
    tech = pos.get("technicals") or {}
    dte_earn = tech.get("days_to_earnings")
    ema20 = tech.get("ema20")
    hi20 = tech.get("high_20d")
    lo20 = tech.get("low_20d")
    res_lvl = tech.get("resistance_level")
    res_lbl = tech.get("resistance_label") or "resistance"
    action = str(pos.get("preliminary_action") or "HOLD_WATCH")
    gain_usd = pos.get("live_gain_usd")

    range_20d_pos: float | None = None
    if px and hi20 and lo20 and hi20 > lo20:
        range_20d_pos = round(max(0.0, min(1.0, (px - lo20) / (hi20 - lo20))), 2)

    base: dict[str, Any] = {
        "symbol": pos["symbol"],
        "live_price": round(float(px), 2) if px else None,
        "avg_cost": round(float(avg_cost), 2) if avg_cost is not None else None,
        "uncovered_contracts": uncovered,
        "covered_contracts_open": int(pos.get("covered_call_contracts_open") or 0),
        "has_open_orders": bool(pos.get("open_orders")),
        "expiration": expiration,
        "dte": dte,
        "is_monthly": is_monthly,
        "range_20d_pos": range_20d_pos,
        "expires_before_earnings": (dte < dte_earn) if (dte is not None and dte_earn is not None) else None,
        "days_to_earnings": dte_earn,
        "target_contract": None,
    }

    if uncovered <= 0:
        base["timing_status"] = "NO_UNCOVERED_LOTS"
        base["reason"] = "All 100-share lots are already covered by open short calls."
        return base

    if not px or px <= 0 or not expiration or not dte or not call_quotes:
        base["timing_status"] = "SKIP_ILLIQUID"
        base["reason"] = "No 20-55 day option chain quotes available."
        return base

    # Evaluate OTM calls between +4% and +22% above current price
    scored: list[tuple[float, dict[str, Any]]] = []
    liquid_found = False
    for q in call_quotes:
        k = float(q["strike"])
        otm_pct = (k / px - 1.0) * 100.0
        if not (4.0 <= otm_pct <= 22.0):
            continue
        bid = float(q.get("bid") or 0.0)
        ask = float(q.get("ask") or 0.0)
        last = float(q.get("last") or 0.0)
        oi = int(q.get("open_interest") or 0)
        crossed = bid > 0 and ask > 0 and bid > ask
        mid = round((bid + ask) / 2.0, 2) if (bid > 0 and ask > 0) else round(last, 2)
        if mid <= 0:
            continue
        spread_pct = round(abs(ask - bid) / mid * 100.0, 1) if (bid > 0 and ask > 0) else 999.0
        is_liquid = (bid > 0) and (not crossed) and (spread_pct <= 30.0) and (oi >= 50)
        if is_liquid:
            liquid_found = True
        ann_yield = round((mid / px) * (365.0 / max(dte, 1)) * 100.0, 1)
        iv_raw = q.get("iv")
        iv_pct = round(float(iv_raw) * 100.0, 1) if iv_raw and float(iv_raw) > 0 else None
        above_avg = (k >= avg_cost) if (avg_cost is not None and avg_cost > 0) else None
        contract = {
            "expiration": expiration,
            "dte": dte,
            "strike": k,
            "otm_pct": round(otm_pct, 1),
            "above_avg_cost": above_avg,
            "bid": round(bid, 2),
            "ask": round(ask, 2),
            "mid": mid,
            "spread_pct": spread_pct,
            "crossed_quote": crossed,
            "open_interest": oi,
            "iv_pct": iv_pct,
            "premium_per_contract_usd": round(mid * 100.0, 2),
            "annualized_yield_pct": ann_yield,
            "effective_exit_price": round(k + mid, 2),
            "liquid": is_liquid,
        }
        # Score: strongly prefer liquid contracts, target ~9-12% OTM, bonus for strike >= avg_cost & tighter spreads
        score = (100.0 if is_liquid else 0.0) - abs(otm_pct - 10.0) * 1.5 - min(spread_pct, 100.0) * 0.4
        if above_avg is True:
            score += 12.0
        elif avg_cost and avg_cost <= px * 1.22 and above_avg is False:
            score -= 6.0
        if oi >= 500:
            score += 5.0
        scored.append((score, contract))

    if not scored:
        base["timing_status"] = "SKIP_ILLIQUID"
        base["reason"] = "No listed OTM calls in the 4%-22% range."
        return base

    scored.sort(key=lambda x: x[0], reverse=True)
    best = scored[0][1]
    base["target_contract"] = best

    if not liquid_found or not best["liquid"]:
        base["timing_status"] = "SKIP_ILLIQUID"
        base["reason"] = (
            f"Best {expiration} ${best['strike']:.2f} call is too thin "
            f"(bid ${best['bid']:.2f} / ask ${best['ask']:.2f}, {best['spread_pct']:.1f}% spread, OI {best['open_interest']})."
        )
        return base

    # Compute base price-timing readiness (independent of tax-harvest hold-off)
    low_yield = best["annualized_yield_pct"] < 8.0 or best["premium_per_contract_usd"] < 20.0
    near_low = (range_20d_pos is not None and range_20d_pos < 0.55) or (ema20 is not None and px < ema20 * 0.995)

    trig_lo = round(max(px * 1.02, float(ema20)), 2) if ema20 and float(ema20) > px else round(px * 1.03, 2)
    trig_hi = round(float(res_lvl), 2) if (res_lvl and float(res_lvl) > trig_lo) else round(trig_lo * 1.04, 2)
    base["trigger_zone"] = f"${trig_lo:.2f}-${trig_hi:.2f}"

    if low_yield:
        price_timing = "WAIT_LOW_YIELD"
        price_reason = (
            f"Yield is too low (${best['premium_per_contract_usd']:.0f}/contract, {best['annualized_yield_pct']:.1f}% ann.); "
            f"wait for a rally into {base['trigger_zone']} or higher implied volatility."
        )
    elif near_low:
        price_timing = "WAIT_FOR_BOUNCE"
        pos_pct = f"{int(round(range_20d_pos * 100))}%" if range_20d_pos is not None else "lower half"
        price_reason = (
            f"Stock sits at {pos_pct} of its 20-day range (below 20-day EMA / resistance); "
            f"wait for a green bounce into {base['trigger_zone']} ({res_lbl}) before writing {expiration} ${best['strike']:.2f} calls."
        )
    else:
        price_timing = "ADVANTAGEOUS_NOW"
        earn_note = (
            " (warning: earnings fall inside this expiration)"
            if base["expires_before_earnings"] is False
            else " (expires before earnings)" if base["expires_before_earnings"] is True else ""
        )
        price_reason = (
            f"Price is well-positioned near upper 20-day range with liquid {expiration} ${best['strike']:.2f} calls "
            f"(${best['mid']:.2f} mid, {best['spread_pct']:.1f}% spread, {best['annualized_yield_pct']:.1f}% ann.){earn_note}."
        )

    # Tax-loss harvest gate: do not lock shares slated for year-end tax harvesting before Dec 31
    tax_harvest_hold = (
        taxable
        and days_left_tax_year <= 45
        and action in {"TAX_LOSS_HARVEST_OR_EXIT", "TAX_LOSS_HARVEST_OR_TRIM", "CUT_DECAY_BLEED"}
        and (gain_usd is not None and gain_usd <= -1000.0)
    )
    if tax_harvest_hold:
        base["timing_status"] = "HOLD_OFF_TAX_HARVEST"
        base["if_holding_instead"] = price_timing
        base["reason"] = (
            f"Do not sell covered calls before Dec 31 if harvesting the ${abs(gain_usd):,.2f} tax loss; "
            f"if keeping shares instead, timing is {price_timing.replace('_', ' ')}: {price_reason}"
        )
    else:
        base["timing_status"] = price_timing
        base["reason"] = price_reason
    return base


def select_actionable_covered_calls(
    portfolio_payload: dict[str, Any] | None,
    *,
    require_pre_earnings: bool = False,
    require_above_cost: bool = False,
) -> list[dict[str, Any]]:
    """Return ADVANTAGEOUS_NOW covered-call opportunities ready for notification."""
    if not portfolio_payload:
        return []
    opps = (portfolio_payload.get("risk_diagnostics") or {}).get("options_opportunities") or []
    pos_by_sym = {
        str(p.get("symbol", "")).upper(): p
        for p in (portfolio_payload.get("core_positions") or [])
        if p.get("symbol")
    }
    ready: list[dict[str, Any]] = []
    for raw in opps:
        if str(raw.get("timing_status") or "") != "ADVANTAGEOUS_NOW":
            continue
        if int(raw.get("uncovered_contracts") or 0) < 1:
            continue
        contract = raw.get("target_contract")
        if not isinstance(contract, dict):
            continue
        if not contract.get("liquid") or contract.get("crossed_quote"):
            continue
        if require_pre_earnings and raw.get("expires_before_earnings") is False:
            continue
        if require_above_cost and contract.get("above_avg_cost") is False:
            continue

        item = dict(raw)
        sym = str(item.get("symbol") or "").upper()
        pos = pos_by_sym.get(sym) or {}
        if item.get("live_price") is None and pos.get("live_price") is not None:
            item["live_price"] = round(float(pos["live_price"]), 2)
        if item.get("avg_cost") is None and pos.get("avg_cost") is not None:
            item["avg_cost"] = round(float(pos["avg_cost"]), 2)
        if "has_open_orders" not in item:
            item["has_open_orders"] = bool(pos.get("open_orders"))
        ready.append(item)

    ready.sort(
        key=lambda x: (
            x.get("expires_before_earnings") is False,
            (x.get("target_contract") or {}).get("above_avg_cost") is False,
            -float((x.get("target_contract") or {}).get("annualized_yield_pct") or 0.0),
            str(x.get("symbol") or ""),
        )
    )
    return ready


def _screen_overlap_map(candidates_payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not candidates_payload:
        return out
    for bk in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
        for c in (candidates_payload.get("buckets") or {}).get(bk) or []:
            t = str(c.get("ticker", "")).upper()
            if t:
                out[t] = {
                    "bucket": int(c.get("bucket", 0)),
                    "direction": str(c.get("direction", "")),
                    "score": c.get("score"),
                    "ref_price": c.get("ref_price"),
                    "stop_price": c.get("stop_price"),
                    "target_price": c.get("target_price"),
                }
    return out


def build_portfolio_analysis(
    positions_path: Path,
    as_of: dt.date | None = None,
    cfg: UniverseConfig | None = None,
    core_min_usd: float = DEFAULT_CORE_MIN_USD,
    taxable: bool = True,
    refresh_market: bool = True,
    include_options: bool = True,
    candidates_payload: dict[str, Any] | None = None,
    cache_records: dict[str, dict[str, Any]] | None = None,
    orders_path: Path | None = None,
) -> dict[str, Any]:
    """Parse holdings (and optional open/filled orders), refresh live data for core positions, and compute analytics."""
    config = cfg or load_universe_config()
    run_day = as_of or dt.date.today()
    parsed = parse_positions_csv(positions_path, cfg=config)
    holdings = parsed["holdings"]
    cash_usd = parsed["cash_usd"]
    overlap_map = _screen_overlap_map(candidates_payload)

    resolved_orders_path: Path | None = None
    if orders_path is not None and Path(orders_path).exists():
        resolved_orders_path = Path(orders_path)
    elif orders_path is None:
        sibling_orders = Path(positions_path).parent / "orders.csv"
        if sibling_orders.exists():
            resolved_orders_path = sibling_orders

    orders_parsed = parse_orders_csv(resolved_orders_path) if resolved_orders_path else None
    open_orders_all = (orders_parsed or {}).get("open_orders") or []
    filled_orders_all = (orders_parsed or {}).get("filled_orders") or []
    open_orders_by_sym: dict[str, list[dict[str, Any]]] = {}
    for o in open_orders_all:
        open_orders_by_sym.setdefault(o["symbol"], []).append(o)

    recent_filled_sells_30d: list[dict[str, Any]] = []
    for o in filled_orders_all:
        act_l = str(o.get("action") or "").lower()
        if not act_l.startswith("sell"):
            continue
        act_date_s = o.get("activity_date")
        if not act_date_s:
            continue
        try:
            act_day = dt.date.fromisoformat(act_date_s)
        except ValueError:
            continue
        days_ago = (run_day - act_day).days
        if 0 <= days_ago <= 30:
            recent_filled_sells_30d.append(
                {
                    "symbol": o["symbol"],
                    "action": o["action"],
                    "qty": o["qty"],
                    "qty_unit": o["qty_unit"],
                    "fill_price": o["fill_price"],
                    "fill_date": act_date_s,
                    "days_ago": days_ago,
                    "wash_sale_clear_date": (act_day + dt.timedelta(days=31)).isoformat(),
                }
            )

    # Identify core tickers that need live market data
    core_symbols = [
        h["symbol"]
        for h in holdings
        if (not h["delisted_or_corp_action"]) and (not h.get("is_option")) and h["csv_market_value"] >= core_min_usd
    ]

    market_by_sym: dict[str, dict[str, Any]] = {}
    options_by_sym: dict[str, dict[str, Any]] = {}

    if cache_records:
        for sym in core_symbols:
            rec = cache_records.get(sym)
            if rec and isinstance(rec.get("market"), dict):
                market_by_sym[sym] = dict(rec["market"])
            if rec and isinstance(rec.get("options_flow"), dict) and rec["options_flow"].get("source") != "skipped":
                options_by_sym[sym] = dict(rec["options_flow"])

    if refresh_market and core_symbols:
        missing = [s for s in core_symbols if s not in market_by_sym]
        if missing:
            snaps: dict[str, MarketSnapshot] = fetch_batch_market_snapshots(missing)
            for sym, snap in snaps.items():
                market_by_sym[sym] = snap.to_dict()

    # Apply live prices when available, otherwise fall back to CSV snapshot price
    enriched: list[dict[str, Any]] = []
    for h in holdings:
        item = dict(h)
        sym = item["symbol"]
        if item.get("is_option"):
            item["price_source"] = "positions_csv"
            item["live_price"] = item["csv_price"]
            item["live_market_value"] = item["csv_market_value"]
            item["live_gain_usd"] = item["csv_gain_usd"]
            item["live_gain_pct"] = item["csv_gain_pct"]
            item["technicals"] = {}
            item["sector"] = None
            item["industry"] = None
            item["market_cap"] = None
            item["screen_overlap"] = None
            enriched.append(item)
            continue
        m = market_by_sym.get(sym) or {}
        live_close = float(m["close"]) if m.get("close") else item["csv_price"]
        item["price_source"] = f"live ({m.get('as_of')})" if m.get("close") else "positions_csv"
        item["live_price"] = round(live_close, 4) if live_close is not None else None
        if live_close is not None and not item["delisted_or_corp_action"]:
            live_mv = round(item["qty"] * live_close, 2)
        else:
            live_mv = item["csv_market_value"]
        item["live_market_value"] = live_mv
        cb = item.get("cost_basis")
        if cb is not None:
            item["live_gain_usd"] = round(live_mv - cb, 2)
            item["live_gain_pct"] = round((live_mv - cb) / cb * 100.0, 2) if cb > 0 else None
        else:
            item["live_gain_usd"] = item["csv_gain_usd"]
            item["live_gain_pct"] = item["csv_gain_pct"]
        item["technicals"] = _technical_posture(live_close, m) if m else {}
        item["sector"] = m.get("sector")
        item["industry"] = m.get("industry")
        item["market_cap"] = m.get("market_cap")
        item["screen_overlap"] = overlap_map.get(sym)
        enriched.append(item)

    # Link open options (such as short covered calls) back to their underlying equities
    active_options_by_under: dict[str, list[dict[str, Any]]] = {}
    for item in enriched:
        if item.get("is_option") and item.get("option_underlying"):
            active_options_by_under.setdefault(item["option_underlying"], []).append(
                {
                    "symbol": item["symbol"],
                    "description": item["description"],
                    "side": item.get("option_side"),
                    "right": item.get("option_right"),
                    "strike": item.get("option_strike"),
                    "expiry": item.get("option_expiry"),
                    "qty": item["qty"],
                    "price": item["live_price"],
                    "market_value": item["live_market_value"],
                    "cost_basis": item["cost_basis"],
                    "gain_usd": item["live_gain_usd"],
                    "gain_pct": item["live_gain_pct"],
                }
            )
    for item in enriched:
        if item.get("is_option"):
            exp_s = str(item.get("option_expiry") or "").strip()
            exp_iso = None
            if len(exp_s) == 10 and "/" in exp_s:
                try:
                    mo, da, yr = exp_s.split("/")
                    exp_iso = f"{int(yr):04d}-{int(mo):02d}-{int(da):02d}"
                except ValueError:
                    exp_iso = None
            elif len(exp_s) >= 10 and "-" in exp_s:
                exp_iso = exp_s[:10]
            item["expired_as_of_run_date"] = bool(exp_iso and exp_iso < run_day.isoformat())
            sym_orders = open_orders_by_sym.get(item["symbol"]) or []
            if sym_orders:
                item["open_orders"] = sym_orders
            continue
        linked = active_options_by_under.get(item["symbol"]) or []
        short_calls = sum(int(abs(o["qty"])) for o in linked if o.get("side") == "SHORT" and o.get("right") == "C")
        if linked:
            item["open_option_positions"] = linked
        item["covered_call_contracts_open"] = short_calls
        item["uncovered_lot_contracts"] = max(int(item.get("optionable_lot_contracts") or 0) - short_calls, 0)
        sym_orders = open_orders_by_sym.get(item["symbol"]) or []
        if sym_orders:
            item["open_orders"] = sym_orders
        sell_orders = [o for o in sym_orders if str(o.get("action") or "").lower().startswith("sell")]
        item["has_open_sell_order"] = bool(sell_orders)
        item["has_downside_stop_order"] = any(bool(o.get("is_downside_stop")) for o in sell_orders)
        item["open_sell_qty"] = round(sum(float(o["qty"]) for o in sell_orders if o.get("qty") is not None), 4)

    # Fetch options flow for optionable core positions (100+ shares, non-ADR/OTC)
    if refresh_market and include_options:
        for item in enriched:
            sym = item["symbol"]
            if (
                sym in core_symbols
                and item.get("optionable_lot_contracts", 0) >= 1
                and item.get("live_price")
                and sym not in options_by_sym
            ):
                try:
                    options_by_sym[sym] = fetch_options_flow(sym, float(item["live_price"]), run_day, max_expirations=2)
                except Exception:
                    pass
    for item in enriched:
        if item["symbol"] in options_by_sym:
            opt = options_by_sym[item["symbol"]]
            has_opt = bool(opt.get("has_options"))
            item["options_flow"] = {
                "has_options": has_opt,
                "source": opt.get("source"),
                "flow_bias": opt.get("flow_bias"),
                "put_call_volume_ratio": opt.get("put_call_volume_ratio"),
                "atm_iv": opt.get("atm_iv"),
                "options_liquid": opt.get("options_liquid"),
                "avg_atm_spread_pct": opt.get("avg_atm_spread_pct"),
                "gex": opt.get("gex") or None,
            }
            if not has_opt:
                item["optionable_lot_contracts"] = 0

    total_invested_mv = round(sum(p["live_market_value"] for p in enriched), 2)
    total_account_value = round(total_invested_mv + cash_usd, 2)
    total_cost_basis = round(sum(p["cost_basis"] for p in enriched if p.get("cost_basis") is not None), 2)
    net_unrealized_usd = round(
        sum(p["live_gain_usd"] for p in enriched if p.get("live_gain_usd") is not None), 2
    )
    net_unrealized_pct = round(net_unrealized_usd / total_cost_basis * 100.0, 2) if total_cost_basis > 0 else None
    total_gains_usd = round(
        sum(p["live_gain_usd"] for p in enriched if (p.get("live_gain_usd") or 0.0) > 0), 2
    )
    total_losses_usd = round(
        sum(p["live_gain_usd"] for p in enriched if (p.get("live_gain_usd") or 0.0) < 0), 2
    )

    for p in enriched:
        p["live_weight_pct"] = round(p["live_market_value"] / total_account_value * 100.0, 2) if total_account_value > 0 else 0.0

    conflicts = detect_conflicting_pairs(enriched)
    conflict_syms = {c["long_symbol"] for c in conflicts} | {c["inverse_symbol"] for c in conflicts}

    year_end = dt.date(run_day.year, 12, 31)
    days_left_tax_year = max((year_end - run_day).days, 0)
    wash_sale_clear_date = (run_day + dt.timedelta(days=31)).isoformat()

    core_positions: list[dict[str, Any]] = []
    small_positions: list[dict[str, Any]] = []
    for p in enriched:
        action, flags = _preliminary_classification(p, conflict_syms, days_left_tax_year)
        p["preliminary_action"] = "ACTIVE_OPTION" if p.get("is_option") else action
        p["flags"] = flags
        if (not p["delisted_or_corp_action"]) and (not p.get("is_option")) and max(p["live_market_value"], p["csv_market_value"]) >= core_min_usd:
            core_positions.append(p)
        else:
            small_positions.append(p)

    core_positions.sort(key=lambda x: x["live_market_value"], reverse=True)
    small_positions.sort(key=lambda x: (not x["delisted_or_corp_action"], x.get("live_gain_usd") or 0.0))

    # Evaluate 20-55 DTE covered-call timing for every optionable core holding
    options_opportunities: list[dict[str, Any]] = []
    if refresh_market and include_options:
        for p in core_positions:
            if (p.get("optionable_lot_contracts") or 0) < 1 or not p.get("live_price"):
                continue
            dte_earn = (p.get("technicals") or {}).get("days_to_earnings")
            exp_s, dte_val, is_m, quotes = _fetch_monthly_call_chain(p["symbol"], run_day, days_to_earnings=dte_earn)
            timing = evaluate_covered_call_timing(
                p, quotes, exp_s, dte_val, is_m, days_left_tax_year=days_left_tax_year, taxable=taxable
            )
            p["options_timing"] = timing
            options_opportunities.append(timing)
        _status_rank = {
            "ADVANTAGEOUS_NOW": 0,
            "WAIT_FOR_BOUNCE": 1,
            "HOLD_OFF_TAX_HARVEST": 2,
            "WAIT_LOW_YIELD": 3,
            "SKIP_ILLIQUID": 4,
            "NO_UNCOVERED_LOTS": 5,
        }
        options_opportunities.sort(key=lambda x: (_status_rank.get(x.get("timing_status", ""), 9), x["symbol"]))

    # Structural diagnostics
    concentrated = [
        {"symbol": p["symbol"], "weight_pct": p["live_weight_pct"], "market_value": p["live_market_value"]}
        for p in core_positions
        if p["live_weight_pct"] >= DEFAULT_CONCENTRATION_PCT
    ]
    top3_weight = round(sum(p["live_weight_pct"] for p in core_positions[:3]), 2)
    top5_weight = round(sum(p["live_weight_pct"] for p in core_positions[:5]), 2)

    decay_positions = [p for p in enriched if p["leveraged_or_decaying"]]
    decay_mv = round(sum(p["live_market_value"] for p in decay_positions), 2)
    decay_loss = round(sum(p["live_gain_usd"] for p in decay_positions if p.get("live_gain_usd") is not None), 2)

    active_options_list = [p for p in small_positions if p.get("is_option")]
    bankrupt_or_corp = [p for p in small_positions if (not p.get("is_option")) and p["delisted_or_corp_action"]]
    leveraged_dust = [p for p in small_positions if (not p.get("is_option")) and (not p["delisted_or_corp_action"]) and p["leveraged_or_decaying"]]
    tax_loss_dust = [
        p for p in small_positions
        if (not p.get("is_option")) and (not p["delisted_or_corp_action"]) and (not p["leveraged_or_decaying"]) and (p.get("live_gain_usd") or 0.0) < 0
    ]
    small_winners = [
        p for p in small_positions
        if (not p.get("is_option")) and (not p["delisted_or_corp_action"]) and (not p["leveraged_or_decaying"]) and (p.get("live_gain_usd") or 0.0) >= 0
    ]

    winners_sorted = sorted(
        [p for p in core_positions if (p.get("live_gain_usd") or 0.0) > 0],
        key=lambda x: x["live_gain_usd"],
        reverse=True,
    )
    losers_sorted = sorted(
        [p for p in enriched if (p.get("live_gain_usd") or 0.0) < 0 and not p["delisted_or_corp_action"] and not p.get("is_option")],
        key=lambda x: x["live_gain_usd"],
    )

    return {
        "run_date": run_day.isoformat(),
        "positions_source": str(positions_path),
        "orders_source": str(resolved_orders_path) if resolved_orders_path else None,
        "account_label": parsed["account_label"],
        "csv_as_of": parsed["as_of_raw"],
        "taxable_account": taxable,
        "core_min_usd": core_min_usd,
        "summary": {
            "total_account_value": total_account_value,
            "invested_market_value": total_invested_mv,
            "cash_usd": cash_usd,
            "cash_pct": round(cash_usd / total_account_value * 100.0, 2) if total_account_value > 0 else 0.0,
            "total_cost_basis": total_cost_basis,
            "net_unrealized_usd": net_unrealized_usd,
            "net_unrealized_pct": net_unrealized_pct,
            "total_unrealized_gains_usd": total_gains_usd,
            "total_unrealized_losses_usd": total_losses_usd,
            "position_count": len(enriched),
            "core_count": len(core_positions),
            "core_value_usd": round(sum(p["live_market_value"] for p in core_positions), 2),
            "core_weight_pct": round(sum(p["live_weight_pct"] for p in core_positions), 2),
            "small_count": len(small_positions),
            "small_value_usd": round(sum(p["live_market_value"] for p in small_positions), 2),
            "delisted_count": len(bankrupt_or_corp),
            "open_orders_count": len(open_orders_all),
        },
        "risk_diagnostics": {
            "concentrated_positions": concentrated,
            "top3_weight_pct": top3_weight,
            "top5_weight_pct": top5_weight,
            "conflicting_pairs": conflicts,
            "open_orders": open_orders_all,
            "recent_filled_sells_30d": recent_filled_sells_30d,
            "active_options": [
                {
                    "symbol": p["symbol"],
                    "underlying": p.get("option_underlying"),
                    "side": p.get("option_side"),
                    "right": p.get("option_right"),
                    "strike": p.get("option_strike"),
                    "expiry": p.get("option_expiry"),
                    "expired_as_of_run_date": bool(p.get("expired_as_of_run_date")),
                    "qty": p["qty"],
                    "price": p["live_price"],
                    "market_value": p["live_market_value"],
                    "cost_basis": p["cost_basis"],
                    "gain_usd": p["live_gain_usd"],
                    "gain_pct": p["live_gain_pct"],
                    "description": p["description"],
                }
                for p in active_options_list
            ],
            "options_opportunities": options_opportunities,
            "leveraged_decay_summary": {
                "count": len(decay_positions),
                "symbols": [p["symbol"] for p in decay_positions],
                "market_value": decay_mv,
                "unrealized_usd": decay_loss,
            },
            "tax_calendar": {
                "taxable": taxable,
                "tax_year": run_day.year,
                "days_left_in_tax_year": days_left_tax_year,
                "wash_sale_clear_date": wash_sale_clear_date,
                "harvestable_losses_usd": round(abs(total_losses_usd), 2),
                "offsettable_gains_usd": total_gains_usd,
                "bankrupt_or_corp_cost_basis_usd": round(
                    sum(p["cost_basis"] for p in bankrupt_or_corp if p.get("cost_basis") is not None), 2
                ),
            },
            "top_winners": [
                {"symbol": p["symbol"], "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"],
                 "market_value": p["live_market_value"]}
                for p in winners_sorted[:5]
            ],
            "top_losers": [
                {"symbol": p["symbol"], "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"],
                 "market_value": p["live_market_value"]}
                for p in losers_sorted[:8]
            ],
            "screen_overlaps": [
                {"symbol": p["symbol"], **p["screen_overlap"]}
                for p in enriched
                if p.get("screen_overlap")
            ],
        },
        "core_positions": core_positions,
        "small_positions": small_positions,
        "small_cleanup_groups": {
            "active_options": [
                {"symbol": p["symbol"], "description": p["description"], "qty": p["qty"],
                 "underlying": p.get("option_underlying"), "side": p.get("option_side"),
                 "strike": p.get("option_strike"), "expiry": p.get("option_expiry"),
                 "market_value": p["live_market_value"], "cost_basis": p["cost_basis"],
                 "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"]}
                for p in active_options_list
            ],
            "bankrupt_or_corp_action": [
                {"symbol": p["symbol"], "description": p["description"], "qty": p["qty"],
                 "market_value": p["live_market_value"], "cost_basis": p["cost_basis"], "gain_usd": p["live_gain_usd"]}
                for p in bankrupt_or_corp
            ],
            "leveraged_or_decaying_dust": [
                {"symbol": p["symbol"], "description": p["description"], "market_value": p["live_market_value"],
                 "cost_basis": p["cost_basis"], "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"]}
                for p in leveraged_dust
            ],
            "tax_loss_cleanup": [
                {"symbol": p["symbol"], "description": p["description"], "market_value": p["live_market_value"],
                 "cost_basis": p["cost_basis"], "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"]}
                for p in tax_loss_dust
            ],
            "small_winners_or_keepers": [
                {"symbol": p["symbol"], "description": p["description"], "market_value": p["live_market_value"],
                 "cost_basis": p["cost_basis"], "gain_usd": p["live_gain_usd"], "gain_pct": p["live_gain_pct"]}
                for p in small_winners
            ],
        },
    }


def render_deterministic_portfolio_markdown(analysis: dict[str, Any]) -> str:
    """Fallback Markdown for ## Portfolio Action Plan built strictly from verified portfolio JSON."""
    s = analysis["summary"]
    rd = analysis["risk_diagnostics"]
    tax = rd["tax_calendar"]
    net_pct_s = f"{s['net_unrealized_pct']:+.1f}%" if s.get("net_unrealized_pct") is not None else "n/a"
    lines: list[str] = [
        f"- **Account Snapshot**: ${s['total_account_value']:,.2f} total value "
        f"(${s['invested_market_value']:,.2f} invested + ${s['cash_usd']:,.2f} cash / {s['cash_pct']:.1f}%), "
        f"cost basis ${s['total_cost_basis']:,.2f}, net unrealized ${s['net_unrealized_usd']:+,.2f} "
        f"({net_pct_s}). {s['core_count']} core holdings (${analysis.get('core_min_usd', 1000):,.0f}+, "
        f"{s['core_weight_pct']:.1f}% of account) and {s['small_count']} small or delisted lots."
    ]
    for c in rd.get("conflicting_pairs") or []:
        lines.append(f"- **Priority 1 — Unwind Conflicting Hedge**: {c['summary']}")
    dec = rd.get("leveraged_decay_summary") or {}
    if dec.get("count"):
        lines.append(
            f"- **Volatility-Decay Drag**: {dec['count']} leveraged/inverse/VIX products "
            f"({', '.join(dec['symbols'])}) hold ${dec['market_value']:,.2f} with ${dec['unrealized_usd']:+,.2f} "
            f"unrealized loss. Daily reset erodes capital over multi-week holds."
        )
    if rd.get("concentrated_positions"):
        conc_s = ", ".join(f"{c['symbol']} ({c['weight_pct']:.1f}%)" for c in rd["concentrated_positions"])
        lines.append(
            f"- **Concentration Risk**: {conc_s}. Top 3 positions equal {rd['top3_weight_pct']:.1f}% of the account."
        )
    if rd.get("open_orders"):
        oo_list = rd["open_orders"]
        stops_n = sum(1 for o in oo_list if o.get("is_downside_stop"))
        oo_syms = ", ".join(f"{o['symbol']} ({o['price_raw']}, {o['timing']})" for o in oo_list[:10])
        more = f" +{len(oo_list) - 10} more" if len(oo_list) > 10 else ""
        lines.append(
            f"- **Open Standing Orders ({len(oo_list)} total; {stops_n} downside stop(s))**: {oo_syms}{more}. "
            "Cancel any open sell order before placing a different exit or writing covered calls on those shares."
        )
    if tax.get("taxable"):
        lines.append(
            f"- **Year-End Tax-Loss Window ({tax['tax_year']})**: {tax['days_left_in_tax_year']} days left in "
            f"{tax['tax_year']}. ${tax['harvestable_losses_usd']:,.2f} in unrealized losses can offset "
            f"${tax['offsettable_gains_usd']:,.2f} in unrealized gains plus up to $3,000 of ordinary income "
            f"(excess carries forward). Wait until after {tax['wash_sale_clear_date']} to re-enter any harvested "
            f"security to avoid a 30-day wash sale."
        )
    lines.append("")
    lines.append("**Core Holdings — Action Queue**")
    for p in analysis.get("core_positions") or []:
        tech = p.get("technicals") or {}
        sup = f"support ${tech['support_level']:.2f}" if tech.get("support_level") else "support n/a"
        res = f"resistance ${tech['resistance_level']:.2f}" if tech.get("resistance_level") else "resistance n/a"
        px_s = f"${p['live_price']:.2f}" if p.get("live_price") is not None else "n/a"
        avg_s = f"${p['avg_cost']:.2f}" if p.get("avg_cost") is not None else "n/a"
        g_usd = f"${p['live_gain_usd']:+,.2f}" if p.get("live_gain_usd") is not None else "n/a"
        g_pct = f"{p['live_gain_pct']:+.1f}%" if p.get("live_gain_pct") is not None else "n/a"
        oo_note = ""
        if p.get("open_orders"):
            oo_parts = [f"{o['action']} {o['qty']:g} {o['price_raw']} ({o['timing']})" for o in p["open_orders"] if o.get("qty") is not None]
            if oo_parts:
                oo_note = " Open orders: " + "; ".join(oo_parts) + "."
        lines.append(
            f"- **{p['symbol']} ({p['preliminary_action'].replace('_', ' ')})**: "
            f"${p['live_market_value']:,.2f} ({p['live_weight_pct']:.1f}% acct), price {px_s} vs "
            f"avg cost {avg_s}, P&L {g_usd} ({g_pct}). "
            f"Trend: {tech.get('trend', 'UNKNOWN')}; {sup}; {res}.{oo_note}"
        )
    small = analysis.get("small_cleanup_groups") or {}
    lines.append("")
    lines.append(
        f"**Small & Delisted Lots Cleanup**: {len(small.get('bankrupt_or_corp_action') or [])} bankrupt/merger lots "
        f"(${tax['bankrupt_or_corp_cost_basis_usd']:,.2f} cost basis for worthless-security review), "
        f"{len(small.get('leveraged_or_decaying_dust') or [])} leveraged dust ETFs, "
        f"{len(small.get('tax_loss_cleanup') or [])} small losing lots, and "
        f"{len(small.get('small_winners_or_keepers') or [])} small winners."
    )
    lines.append(
        "- *Research and tax-awareness summary only — not personalized financial or tax advice. Verify lot-level cost "
        "basis and 30-day wash-sale dates with your broker or tax advisor before acting.*"
    )
    return "\n".join(lines)


def default_positions_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / "positions.csv"


def default_orders_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / "orders.csv"
