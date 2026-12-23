"""Add company name, sector, industry, 1m/3m performance vs the large-cap sector ETF (`rel_perf`), the small-cap
sector ETF (`rel_perf_smallcap`) and an industry ETF (`rel_perf_industry`), and a peer valuation line
(`peer_valuation`) to each candidate.

Every network read goes through one fetcher object (info(ticker) -> dict, closes(ticker, end) -> list of
(ISO date, close) pairs, oldest first, ending on or before `end`) so tests inject a fake. A failure on one ticker
leaves that field null; nothing here raises.

Returns are measured as of the report's run_date, over the trading days the stock and its ETF BOTH have, so a halted
stock and its ETF always cover the same calendar span, and re-rendering an old report never uses today's prices.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol

SECTOR_ETF = {
    "Technology": "XLK",
    "Financial Services": "XLF",
    "Healthcare": "XLV",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Energy": "XLE",
    "Industrials": "XLI",
    "Basic Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
    "Communication Services": "XLC",
}
DEFAULT_ETF = "IWM"
# Small-cap comparison (review item 20, 2026-12-03): Invesco S&P SmallCap 600 sector funds, closer to our small and
# mid-cap names than the large-cap SPDR sector funds above (which are kept: no comparison is dropped). All nine
# returned bars and a fund name from Yahoo on 2026-12-03. No small-cap real-estate fund exists in that family.
SMALLCAP_SECTOR_ETF = {
    "Technology": "PSCT",
    "Healthcare": "PSCH",
    "Financial Services": "PSCF",
    "Industrials": "PSCI",
    "Consumer Cyclical": "PSCD",
    "Consumer Defensive": "PSCC",
    "Energy": "PSCE",
    "Basic Materials": "PSCM",
    "Utilities": "PSCU",
    "Communication Services": "PSCU",  # the fund covers utilities and communication services
}
# Industry funds for Yahoo industries with a common, liquid industry ETF (equal-weight SPDR funds where they exist,
# so small members count). Industries not listed get no industry comparison, and the candidate says so. Every fund
# below (and VNQ) returned Yahoo bars on 2026-12-03.
INDUSTRY_ETF = {
    "Biotechnology": "XBI",
    "Drug Manufacturers - Specialty & Generic": "XPH",
    "Medical Devices": "XHE",
    "Medical Instruments & Supplies": "XHE",
    "Health Information Services": "XHS",
    "Medical Care Facilities": "XHS",
    "Banks - Regional": "KRE",
    "Banks - Diversified": "KBE",
    "Insurance - Property & Casualty": "KIE",
    "Insurance - Life": "KIE",
    "Insurance - Diversified": "KIE",
    "Capital Markets": "KCE",
    "Asset Management": "KCE",
    "Semiconductors": "XSD",
    "Semiconductor Equipment & Materials": "XSD",
    "Software - Application": "XSW",
    "Software - Infrastructure": "XSW",
    "Oil & Gas E&P": "XOP",
    "Oil & Gas Equipment & Services": "XES",
    "Aerospace & Defense": "XAR",
    "Residential Construction": "XHB",
    "Specialty Retail": "XRT",
    "Apparel Retail": "XRT",
    "Internet Retail": "XRT",
    "Gold": "GDXJ",
    "Other Precious Metals & Mining": "GDXJ",
    "Steel": "SLX",
    "Solar": "TAN",
    "Airlines": "JETS",
    "Uranium": "URA",
}
WINDOWS = {"1m": 21, "3m": 63}
FIELDS = ("company_name", "sector", "industry", "sector_etf", "rel_perf",
          "smallcap_sector_etf", "rel_perf_smallcap", "industry_etf", "rel_perf_industry", "peer_valuation")
VALUATION_KEYS = {
    "trailing_pe": "trailingPE",
    "forward_pe": "forwardPE",
    "price_to_sales": "priceToSalesTrailing12Months",
    "price_to_book": "priceToBook",
    "ev_to_ebitda": "enterpriseToEbitda",
    "ev_to_revenue": "enterpriseToRevenue",
}


class Fetcher(Protocol):
    def info(self, ticker: str) -> dict[str, Any]: ...
    def closes(self, ticker: str, end: date) -> list[tuple[str, float]]: ...


class YahooFetcher:
    def info(self, ticker: str) -> dict[str, Any]:
        import yfinance as yf

        return dict(yf.Ticker(ticker).info or {})

    def closes(self, ticker: str, end: date) -> list[tuple[str, float]]:
        import yfinance as yf

        hist = yf.Ticker(ticker).history(start=(end - timedelta(days=200)).isoformat(),
                                         end=(end + timedelta(days=1)).isoformat(), interval="1d", auto_adjust=True)
        return closes_from_history(hist)


def closes_from_history(hist: Any, now: Any = None) -> list[tuple[str, float]]:
    """(date, close) pairs, with today's unfinished bar dropped during the session, so `rel_perf` on a retry run is
    measured to the last completed close for the stock and its funds alike."""
    from src.ingest.market_data import drop_in_progress_bar

    if hist is None or hist.empty:
        return []
    hist, _ = drop_in_progress_bar(hist, now)
    closes = hist["Close"].dropna()
    return [(ts.date().isoformat(), float(v)) for ts, v in closes.items()]


def etf_for(sector: str | None) -> str:
    return SECTOR_ETF.get(sector or "", DEFAULT_ETF)


def industry_etf_for(industry: str | None) -> str | None:
    ind = industry or ""
    if ind.startswith("REIT"):
        return "VNQ"  # Yahoo's REIT industries all start "REIT - "
    return INDUSTRY_ETF.get(ind)


def _valuation(info: dict[str, Any]) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for key, src in VALUATION_KEYS.items():
        try:
            v = float(info.get(src)) if info.get(src) is not None else None
        except (TypeError, ValueError):
            v = None
        out[key] = round(v, 2) if v is not None and v == v else None
    return out


def peer_valuation(stock_info: dict[str, Any], funds: dict[str, tuple[str | None, dict[str, Any]]]) -> dict[str, Any]:
    """The stock's valuation multiples beside the trailing P/E (and P/B) Yahoo reports for its comparison funds.
    Fund P/E is the holdings' weighted figure Yahoo publishes; a missing figure is null and `note` says what is
    missing. funds: {"smallcap_sector": (etf, info), "industry": (etf, info), "large_cap_sector": (etf, info)}."""
    stock = _valuation(stock_info)
    peers: dict[str, Any] = {}
    for label, (etf, info) in funds.items():
        if not etf:
            continue
        v = _valuation(info)
        peers[label] = {"etf": etf, "trailing_pe": v["trailing_pe"], "price_to_book": v["price_to_book"]}
    missing = [k for k, v in stock.items() if v is None]
    notes = []
    if len(missing) == len(stock):
        notes.append("no valuation figures for the stock on Yahoo")
    elif missing:
        notes.append("not reported for the stock: " + ", ".join(missing))
    if stock["trailing_pe"] is None and stock_info.get("trailingEps") is not None:
        try:
            if float(stock_info["trailingEps"]) <= 0:
                notes.append("no trailing P/E: trailing earnings are negative")
        except (TypeError, ValueError):
            pass
    if not any(p.get("trailing_pe") is not None for p in peers.values()):
        notes.append("no fund P/E available to compare with")
    return {"stock": stock, "funds": peers, "source": "Yahoo", "note": "; ".join(notes) or None}


STALE_DAYS = 7  # the stock's last shared close must be within a week of the ETF's, or the comparison is dropped


def _paired_returns(stock: list[tuple[str, float]] | None, etf: list[tuple[str, float]] | None,
                    end: date) -> dict[str, dict[str, float | None]]:
    """1m/3m returns of stock and ETF over the same shared trading days, ending on or before `end`."""
    empty = {k: {"stock": None, "etf": None} for k in WINDOWS}
    if not stock or not etf:
        return empty
    cut = end.isoformat()
    s = {d: v for d, v in stock if d <= cut and v}
    e = {d: v for d, v in etf if d <= cut and v}
    common = sorted(set(s) & set(e))
    if not common or (date.fromisoformat(max(e)) - date.fromisoformat(common[-1])).days > STALE_DAYS:
        return empty
    out: dict[str, dict[str, float | None]] = {}
    for key, n in WINDOWS.items():
        if len(common) > n:
            a, b = common[-1 - n], common[-1]
            out[key] = {"stock": round(s[b] / s[a] - 1.0, 4), "etf": round(e[b] / e[a] - 1.0, 4)}
        else:
            out[key] = {"stock": None, "etf": None}
    return out


def _report_date(payload: dict[str, Any], path: Path) -> date | None:
    """The report's own date: its run_date, else the YYYY-MM-DD in the file name, else None."""
    for raw in (payload.get("run_date"), re.search(r"\d{4}-\d{2}-\d{2}", path.name)):
        text = raw.group(0) if isinstance(raw, re.Match) else raw
        try:
            return date.fromisoformat(str(text))
        except (TypeError, ValueError):
            continue
    return None


def _all_candidates(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for items in payload.get("buckets", {}).values() for c in items]


def needs_enrichment(path: Path) -> bool:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return False
    return any(any(k not in c for k in FIELDS) for c in _all_candidates(payload))


def enrich_candidates(
    path: Path,
    fetcher: Fetcher | None = None,
    give_up: Callable[[], bool] | None = None,
    lazy_prices_fetcher: Callable[[str, int | None], dict[str, Any]] | None = None,
    news_fetcher: Callable[[str, date], list[dict[str, Any]]] | None = None,
    eight_k_fetcher: Callable[[str, int | None, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> None:
    """Add names, sector, relative returns, optional Lazy Prices 10-Q/10-K diff scores, recent company news, and 8-K excerpts.
    `give_up()` is asked before each candidate; once it is true the rest are left without the fields and what was done is still saved."""
    path = Path(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    cands = [
        c for c in _all_candidates(payload)
        if any(k not in c for k in FIELDS)
        or (lazy_prices_fetcher is not None and not c.get("lazy_prices") and int(c.get("bucket", 1)) != 4)
        or (news_fetcher is not None and "recent_news" not in c and int(c.get("bucket", 1)) != 4)
        or (eight_k_fetcher is not None and "eight_k_summaries" not in c and int(c.get("bucket", 1)) != 4)
    ]
    if not cands:
        return
    fetcher = fetcher or YahooFetcher()
    cache_info: dict[str, dict[str, Any]] = {}
    cache_closes: dict[str, list[tuple[str, float]] | None] = {}
    end = _report_date(payload, path)  # None: no trustworthy report date, so no comparison (never today's prices)

    def info(t: str) -> dict[str, Any]:
        if t not in cache_info:
            try:
                cache_info[t] = fetcher.info(t) or {}
            except Exception as exc:
                print(f"warning: enrich info {t}: {exc}", file=sys.stderr)
                cache_info[t] = {}
        return cache_info[t]

    def closes(t: str) -> list[tuple[str, float]] | None:
        if t not in cache_closes:
            try:
                cache_closes[t] = fetcher.closes(t, end)
            except Exception as exc:
                print(f"warning: enrich history {t}: {exc}", file=sys.stderr)
                cache_closes[t] = None
        return cache_closes[t]

    for c in cands:
        if give_up is not None and give_up():
            print("warning: enrichment stopped early: out of time", file=sys.stderr)
            break
        t = str(c["ticker"]).upper()
        i = info(t)
        sector = i.get("sector") or None
        c.setdefault("company_name", i.get("longName") or i.get("shortName") or None)
        c.setdefault("sector", sector)
        c.setdefault("industry", i.get("industry") or None)
        etf = etf_for(sector)
        c.setdefault("sector_etf", etf)
        if "rel_perf" not in c:
            if end is None:
                c["rel_perf"] = {k: {"stock": None, "etf": None} for k in WINDOWS}
            else:
                c["rel_perf"] = _paired_returns(closes(t), closes(etf), end)
        # Small-cap sector fund and industry fund, same shared-days method as rel_perf (review item 20)
        small = SMALLCAP_SECTOR_ETF.get(sector or "")
        ind_etf = industry_etf_for(c.get("industry"))
        for key, fund, why_none in (
            ("smallcap", small, "no small-cap sector fund for this sector" if sector else "sector unknown"),
            ("industry", ind_etf, "no industry fund mapped for this industry" if c.get("industry") else "industry unknown"),
        ):
            name = "smallcap_sector_etf" if key == "smallcap" else "industry_etf"
            c.setdefault(name, fund)
            rel_key = f"rel_perf_{key}"
            if rel_key not in c:
                if fund is None:
                    c[rel_key] = {"unavailable": why_none}
                elif end is None:
                    c[rel_key] = {"unavailable": "no report date to measure to"}
                else:
                    c[rel_key] = _paired_returns(closes(t), closes(fund), end)
        if "peer_valuation" not in c:
            c["peer_valuation"] = peer_valuation(
                i, {"smallcap_sector": (small, info(small) if small else {}),
                    "industry": (ind_etf, info(ind_etf) if ind_etf else {}),
                    "large_cap_sector": (etf, info(etf))})
        if lazy_prices_fetcher is not None and not c.get("lazy_prices") and int(c.get("bucket", 1)) != 4:
            cik = (c.get("sec") or {}).get("cik")
            try:
                lp = lazy_prices_fetcher(t, cik)
            except Exception as exc:
                lp = {"available": False, "reason": f"Lazy Prices error: {type(exc).__name__}"}
            c["lazy_prices"] = lp
            if isinstance(lp, dict) and lp.get("available") and lp.get("signal") == "HIGH_CHANGE":
                if str(c.get("direction", "")).upper() == "LONG":
                    msg = f"LAZY PRICES FILING SHIFT: {lp.get('summary')} — verify Risk Factors and MD&A wording changes."
                    if msg not in (c.get("warnings") or []):
                        c.setdefault("warnings", []).append(msg)
                else:
                    msg = f"Lazy Prices filing shift: {lp.get('summary')}"
                    if msg not in (c.get("reasons") or []):
                        c.setdefault("reasons", []).append(msg)
        if news_fetcher is not None and "recent_news" not in c and int(c.get("bucket", 1)) != 4 and end is not None:
            try:
                c["recent_news"] = news_fetcher(t, end) or []
            except Exception:
                c["recent_news"] = []
        if eight_k_fetcher is not None and "eight_k_summaries" not in c and int(c.get("bucket", 1)) != 4:
            cik = (c.get("sec") or {}).get("cik")
            events = (c.get("sec") or {}).get("eight_k_events") or []
            try:
                c["eight_k_summaries"] = eight_k_fetcher(t, cik, events) if (cik and events) else []
            except Exception:
                c["eight_k_summaries"] = []

    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
