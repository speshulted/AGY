"""Free deterministic Stage 1 news grounding for Equity Pulse (Finnhub free tier + Yahoo Finance RSS).

Fetches compact, dated recent headlines per ticker in Python before Stage 2 so cloud LLM runs
get live breaking-news grounding for $0 without requiring paid Gemini `google_search` API billing.
API keys are passed strictly via request headers (never embedded in URLs or logged in errors).
"""

from __future__ import annotations

import datetime as dt
import email.utils
import os
import time
import xml.etree.ElementTree as ET
from typing import Any

import requests

from src.config import load_env

FINNHUB_COMPANY_NEWS_URL = "https://finnhub.io/api/v1/company-news"
YAHOO_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"


def _format_unix_date(ts: Any) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def _format_rss_date(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(raw.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return raw.strip()[:10]


def _fetch_finnhub_headlines(
    ticker: str,
    start_str: str,
    end_str: str,
    api_key: str,
    *,
    max_items: int,
    timeout: float,
    session: requests.Session,
) -> list[dict[str, str]]:
    resp = session.get(
        FINNHUB_COMPANY_NEWS_URL,
        params={"symbol": ticker, "from": start_str, "to": end_str},
        headers={"X-Finnhub-Token": api_key, "User-Agent": "EquityPulseResearch/1.0"},
        timeout=timeout,
    )
    if getattr(resp, "status_code", 200) >= 400:
        return []
    rows = resp.json()
    if not isinstance(rows, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    rows_sorted = sorted(
        (r for r in rows if isinstance(r, dict)),
        key=lambda r: float(r.get("datetime") or 0.0),
        reverse=True,
    )
    for row in rows_sorted:
        headline = " ".join(str(row.get("headline") or "").split()).strip()
        if not headline:
            continue
        key = headline.lower()
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, str] = {
            "date": _format_unix_date(row.get("datetime")),
            "source": " ".join(str(row.get("source") or "Finnhub").split())[:40],
            "headline": headline[:160],
        }
        out.append(item)
        if len(out) >= max_items:
            break
    return out


def _fetch_yahoo_rss_headlines(
    ticker: str,
    *,
    max_items: int,
    timeout: float,
    session: requests.Session,
) -> list[dict[str, str]]:
    resp = session.get(
        YAHOO_RSS_URL,
        params={"s": ticker, "region": "US", "lang": "en-US"},
        headers={"User-Agent": "EquityPulseResearch/1.0"},
        timeout=timeout,
    )
    if getattr(resp, "status_code", 200) >= 400:
        return []
    raw_xml = getattr(resp, "text", "") or ""
    if not raw_xml.strip():
        return []
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item_el in root.findall(".//item"):
        title = " ".join((item_el.findtext("title") or "").split()).strip()
        if not title:
            continue
        key = title.lower()
        if key in seen:
            continue
        seen.add(key)
        pub_date = _format_rss_date(item_el.findtext("pubDate"))
        out.append({"date": pub_date, "source": "Yahoo Finance RSS", "headline": title[:160]})
        if len(out) >= max_items:
            break
    return out


def fetch_ticker_news_headlines(
    tickers: list[str],
    as_of: str | dt.date,
    *,
    lookback_days: int = 7,
    max_items: int = 4,
    timeout: float = 6.0,
    budget_sec: float = 25.0,
    session: requests.Session | None = None,
    api_key: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Fetch compact dated headlines per ticker using Finnhub (free tier) with Yahoo RSS fallback.

    Non-fatal by design: network or parse errors on one ticker never fail the pipeline.
    """
    load_env()
    end_date = dt.date.fromisoformat(str(as_of)[:10]) if not isinstance(as_of, dt.date) else as_of
    start_str = (end_date - dt.timedelta(days=max(1, int(lookback_days)))).isoformat()
    end_str = end_date.isoformat()
    key = (api_key if api_key is not None else os.environ.get("FINNHUB_API_KEY", "")).strip()
    sess = session or requests.Session()
    deadline = time.monotonic() + max(1.0, float(budget_sec))

    results: dict[str, list[dict[str, str]]] = {}
    unique_tickers: list[str] = []
    seen_t: set[str] = set()
    for t in tickers:
        sym = str(t or "").strip().upper()
        if sym and sym not in seen_t:
            seen_t.add(sym)
            unique_tickers.append(sym)

    for sym in unique_tickers:
        if time.monotonic() > deadline:
            break
        items: list[dict[str, str]] = []
        if key:
            try:
                items = _fetch_finnhub_headlines(
                    sym, start_str, end_str, key, max_items=max_items, timeout=timeout, session=sess
                )
            except Exception:
                items = []
        if not items and time.monotonic() <= deadline:
            try:
                items = _fetch_yahoo_rss_headlines(sym, max_items=max_items, timeout=timeout, session=sess)
            except Exception:
                items = []
        if items:
            results[sym] = items
    return results
