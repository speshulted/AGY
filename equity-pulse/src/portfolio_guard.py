"""Deterministic Portfolio Correlation & Risk-Budget Guard for Equity Pulse candidates.

Strictly research-only: compares daily setup candidates against an active portfolio snapshot
(`portfolio_YYYY-MM-DD.json`) to flag direct ticker overlaps, correlated sector concentration,
and volatility-adjusted educational position-size ceilings (1% risk-per-trade rule).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

# Fallback sector map for major ETFs and liquid names when sector is missing from a portfolio row
TICKER_SECTOR_FALLBACK: dict[str, str] = {
    "XLK": "Technology", "SMH": "Technology", "IGV": "Technology", "QQQ": "Technology",
    "TQQQ": "Technology", "SQQQ": "Technology", "SOXL": "Technology", "SOXS": "Technology",
    "NVDA": "Technology", "AAPL": "Technology", "MSFT": "Technology", "AMD": "Technology",
    "PLTR": "Technology", "FSLY": "Technology", "PENG": "Technology", "VPG": "Technology",
    "GOOG": "Communication Services", "GOOGL": "Communication Services", "META": "Communication Services",
    "XLC": "Communication Services",
    "XLE": "Energy", "USO": "Energy", "UNG": "Energy", "ET": "Energy", "PAM": "Energy",
    "XLF": "Financial Services", "KRE": "Financial Services",
    "XLV": "Healthcare", "XBI": "Healthcare",
    "XLI": "Industrials", "ITA": "Industrials", "RNMBY": "Industrials", "THLEF": "Industrials",
    "GRDN": "Industrials",
    "XLP": "Consumer Defensive", "DLTR": "Consumer Defensive",
    "XLY": "Consumer Cyclical", "XHB": "Consumer Cyclical", "XRT": "Consumer Cyclical",
    "KSS": "Consumer Cyclical", "QS": "Consumer Cyclical",
    "XLB": "Basic Materials", "GLD": "Basic Materials", "IAU": "Basic Materials", "SLV": "Basic Materials",
    "PPLT": "Basic Materials", "GDX": "Basic Materials", "GDXJ": "Basic Materials", "COPX": "Basic Materials",
    "URA": "Basic Materials",
    "XLU": "Utilities",
    "XLRE": "Real Estate", "VNQ": "Real Estate",
    "TLT": "Fixed Income", "IEF": "Fixed Income", "SHY": "Fixed Income", "SGOV": "Fixed Income",
    "HYG": "Fixed Income", "LQD": "Fixed Income", "TIP": "Fixed Income",
    "IBIT": "Crypto", "FBTC": "Crypto", "ETHA": "Crypto",
    "SPY": "Broad Equity", "IWM": "Broad Equity", "DIA": "Broad Equity", "MDY": "Broad Equity",
    "VO": "Broad Equity", "VTI": "Broad Equity",
}

_DESC_SECTOR_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("SEMICONDUCTOR", "SOFTWARE", "CLOUD", "TECH", "NVIDIA", "PALANTIR", "FASTLY"), "Technology"),
    (("ALPHABET", "GOOGLE", "TELECOM", "COMMUNICATION", "MEDIA"), "Communication Services"),
    (("ENERGY", "OIL", "GAS", "PIPELINE", "PETROL"), "Energy"),
    (("DEFENSE", "AEROSPACE", "INDUSTRIAL", "RHEINMETALL", "THALES", "ENGINEERING"), "Industrials"),
    (("SILVER", "GOLD", "MINING", "METAL", "COPPER", "MATERIAL"), "Basic Materials"),
    (("RETAIL", "DOLLAR", "KOHL", "CONSUMER", "AUTO", "BATTERY"), "Consumer Cyclical"),
    (("BANK", "FINANC", "INSURANCE", "CAPITAL", "CREDIT"), "Financial Services"),
    (("BIOTECH", "PHARMA", "HEALTH", "MEDICAL", "THERAPEUT"), "Healthcare"),
    (("REIT", "REAL ESTATE", "PROPERTY"), "Real Estate"),
    (("TREASURY", "BOND", "FIXED INCOME"), "Fixed Income"),
)


def _infer_sector(symbol: str, explicit_sector: str | None = None, description: str | None = None) -> str | None:
    if explicit_sector and str(explicit_sector).strip():
        return str(explicit_sector).strip()
    sym = str(symbol or "").strip().upper()
    if sym in TICKER_SECTOR_FALLBACK:
        return TICKER_SECTOR_FALLBACK[sym]
    desc = str(description or "").upper()
    if desc:
        for keywords, sector in _DESC_SECTOR_KEYWORDS:
            if any(k in desc for k in keywords):
                return sector
    return None


def evaluate_candidate_guard(
    candidate: dict[str, Any],
    portfolio_payload: dict[str, Any] | None,
    *,
    max_risk_per_trade_pct: float = 0.01,
    max_position_pct: float = 0.10,
    max_sector_pct: float = 0.25,
) -> dict[str, Any]:
    """Compute volatility-adjusted size guide and portfolio/sector overlap diagnostics for one candidate."""
    ticker = str(candidate.get("ticker") or "").upper()
    direction = str(candidate.get("direction") or "LONG").upper()
    entry_lo = candidate.get("entry_low") or candidate.get("ref_price")
    entry_hi = candidate.get("entry_high") or entry_lo
    stop_p = candidate.get("stop_price")

    entry_mid = (
        (float(entry_lo) + float(entry_hi)) / 2.0
        if entry_lo is not None and entry_hi is not None
        else None
    )
    stop_dist_pct = (
        abs(entry_mid - float(stop_p)) / entry_mid
        if entry_mid and entry_mid > 0 and stop_p is not None
        else None
    )
    # Volatility-adjusted educational sizing ceiling: risk_pct / stop_distance_pct, capped at max_position_pct
    if stop_dist_pct is not None and stop_dist_pct > 0:
        raw_weight = max_risk_per_trade_pct / max(stop_dist_pct, 0.01)
        suggested_weight_pct = round(min(max_position_pct, raw_weight) * 100.0, 2)
    else:
        suggested_weight_pct = round(max_position_pct * 50.0, 2)

    account_val = None
    core_by_sym: dict[str, dict[str, Any]] = {}
    sector_holdings: dict[str, list[tuple[str, float]]] = {}
    if portfolio_payload:
        acct_raw = (portfolio_payload.get("summary") or {}).get("total_account_value")
        if acct_raw is not None and float(acct_raw) > 0:
            account_val = float(acct_raw)
        for p in portfolio_payload.get("core_positions") or []:
            if p.get("delisted_or_corp_action") or p.get("is_option"):
                continue
            sym = str(p.get("symbol") or "").upper()
            if not sym:
                continue
            wt = float(p.get("live_weight_pct") or 0.0)
            sec = _infer_sector(sym, p.get("sector"), p.get("description"))
            core_by_sym[sym] = {"weight_pct": wt, "sector": sec, "action": p.get("preliminary_action")}
            if sec:
                sector_holdings.setdefault(sec, []).append((sym, wt))

    cand_sector = _infer_sector(ticker, candidate.get("sector"), candidate.get("company_name"))
    flags: list[str] = []
    status = "CLEAR"

    held = core_by_sym.get(ticker)
    if held is not None:
        if direction == "LONG":
            status = "CONCENTRATED"
            flags.append(
                f"ALREADY HELD: {ticker} is {held['weight_pct']:.1f}% of account — avoid doubling exposure without trimming."
            )
        else:
            status = "CAUTION"
            flags.append(
                f"HEDGES EXISTING LONG: {ticker} is currently {held['weight_pct']:.1f}% of account."
            )

    sector_overlap_tickers: list[str] = []
    sector_weight_pct = 0.0
    if cand_sector and cand_sector in sector_holdings:
        peers = [(s, w) for s, w in sector_holdings[cand_sector] if s != ticker]
        sector_overlap_tickers = [s for s, _ in peers]
        sector_weight_pct = round(sum(w for _, w in sector_holdings[cand_sector]), 2)
        projected_sector_pct = round(sector_weight_pct + (suggested_weight_pct if direction == "LONG" else 0.0), 2)
        if direction == "LONG" and peers:
            if projected_sector_pct >= max_sector_pct * 100.0:
                status = "CONCENTRATED"
                flags.append(
                    f"CORRELATED SECTOR CAP ({cand_sector}): existing holdings {', '.join(sector_overlap_tickers[:5])} "
                    f"total {sector_weight_pct:.1f}% (projected {projected_sector_pct:.1f}% >= {max_sector_pct * 100:.0f}% cap)."
                )
            elif sector_weight_pct >= 12.0 or len(peers) >= 2:
                if status == "CLEAR":
                    status = "CAUTION"
                flags.append(
                    f"SECTOR OVERLAP ({cand_sector}): already hold {', '.join(sector_overlap_tickers[:5])} "
                    f"({sector_weight_pct:.1f}% of account)."
                )

    risk_budget_usd = round(account_val * max_risk_per_trade_pct, 2) if account_val else None
    suggested_max_usd = round(account_val * (suggested_weight_pct / 100.0), 2) if account_val else None
    suggested_max_shares = (
        int(suggested_max_usd // entry_mid)
        if (suggested_max_usd is not None and entry_mid and entry_mid > 0)
        else None
    )

    size_note = f"Illustrative 1%-risk cap: <= {suggested_weight_pct:.1f}% of account"
    if suggested_max_usd is not None and suggested_max_shares is not None:
        size_note += f" (~${suggested_max_usd:,.0f} / ~{suggested_max_shares:,} sh; ${risk_budget_usd:,.0f} risk budget)"
    if stop_dist_pct is not None:
        size_note += f" on {stop_dist_pct * 100:.1f}% stop distance"

    return {
        "status": status,
        "candidate_sector": cand_sector,
        "already_held": held is not None,
        "held_weight_pct": round(held["weight_pct"], 2) if held else 0.0,
        "sector_overlap_tickers": sector_overlap_tickers,
        "sector_weight_pct": sector_weight_pct,
        "stop_distance_pct": round(stop_dist_pct * 100.0, 2) if stop_dist_pct is not None else None,
        "suggested_max_weight_pct": suggested_weight_pct,
        "risk_budget_usd": risk_budget_usd,
        "suggested_max_usd": suggested_max_usd,
        "suggested_max_shares": suggested_max_shares,
        "size_note": size_note,
        "flags": flags,
    }


def apply_portfolio_guard(
    candidates_path: Path,
    portfolio_path: Path | None = None,
    *,
    max_risk_per_trade_pct: float = 0.01,
    max_position_pct: float = 0.10,
    max_sector_pct: float = 0.25,
) -> dict[str, Any]:
    """Attach `portfolio_guard` diagnostics to every candidate in `candidates_YYYY-MM-DD.json` atomically."""
    c_path = Path(candidates_path)
    payload = json.loads(c_path.read_text(encoding="utf-8"))
    port_payload = (
        json.loads(Path(portfolio_path).read_text(encoding="utf-8"))
        if portfolio_path and Path(portfolio_path).exists()
        else None
    )

    counts = {"CLEAR": 0, "CAUTION": 0, "CONCENTRATED": 0}
    total = 0
    for items in (payload.get("buckets") or {}).values():
        for c in items or []:
            guard = evaluate_candidate_guard(
                c,
                port_payload,
                max_risk_per_trade_pct=max_risk_per_trade_pct,
                max_position_pct=max_position_pct,
                max_sector_pct=max_sector_pct,
            )
            c["portfolio_guard"] = guard
            if guard["flags"]:
                for fl in guard["flags"]:
                    if fl not in (c.get("warnings") or []):
                        c.setdefault("warnings", []).append(fl)
            counts[guard["status"]] = counts.get(guard["status"], 0) + 1
            total += 1

    fd, tmp = tempfile.mkstemp(dir=str(c_path.parent), prefix=c_path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, c_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    return {
        "ok": True,
        "candidates_path": str(c_path),
        "portfolio_used": bool(port_payload),
        "candidates_checked": total,
        "status_counts": counts,
    }
