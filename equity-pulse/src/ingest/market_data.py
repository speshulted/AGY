"""Batched OHLCV market data ingestion (yfinance primary + Stooq CSV fallback) & SQLite cache."""

from __future__ import annotations

import datetime as dt
import io
import sys
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from src.config import CACHE_DB_PATH


@dataclass
class MarketSnapshot:
    ticker: str
    as_of: str
    close: float
    prev_close: float
    gap_pct: float
    sma20: float | None
    ema20: float | None
    sma50: float | None
    sma200: float | None
    high_20d: float | None
    low_20d: float | None
    high_55d: float | None
    low_50d: float | None
    high_52w: float | None
    low_52w: float | None
    atr14: float | None
    atr_extension: float | None
    avg_vol_20d: float | None
    rvol_20d: float | None
    avg_dollar_vol_20d: float | None
    market_cap: float | None = None
    float_shares: float | None = None
    enterprise_value: float | None = None
    exchange: str = ""
    quote_type: str = "EQUITY"
    days_to_earnings: int | None = None
    prev_close_below_ema20: bool = False
    has_lower_high_under_sma50: bool = False
    stabilizing_rs: bool = False
    failed_earnings_reaction: bool = False
    # Added 2026-12-03 (review items 10, 15)
    float_estimated: bool = False          # float_shares is SEC shares outstanding (Yahoo float missing), so too high
    dropped_in_progress_bar: bool = False  # run was mid-session: today's unfinished bar dropped, last close used
    sector: str | None = None              # Yahoo sector / industry from the same .info read (forensic applicability)
    industry: str | None = None
    recent_ohlc: list[dict[str, Any]] | None = None  # last 15 completed sessions, oldest first (earnings reaction)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


NY = ZoneInfo("America/New_York")
SESSION_OPEN = dt.time(9, 30)
SESSION_CLOSE = dt.time(16, 0)


def drop_in_progress_bar(df: pd.DataFrame, now: dt.datetime | None = None) -> tuple[pd.DataFrame, bool]:
    """Drop today's bar when the run happens during the session (09:30-16:00 New York time on a weekday): yfinance then
    returns the unfinished day, whose volume is partial and whose 'close' is a mid-day price. The screen then works
    on the last completed session. A holiday has no bar for today, so nothing is dropped. An early-close day
    (13:00) still drops the bar until 16:00: conservative, it only delays that day's data to the next run."""
    if df is None or df.empty:
        return df, False
    now_et = (now or dt.datetime.now(dt.timezone.utc)).astimezone(NY)
    if now_et.weekday() >= 5 or not (SESSION_OPEN <= now_et.time() < SESSION_CLOSE):
        return df, False
    last = df.index[-1]
    last_date = last.date() if hasattr(last, "date") else dt.date.fromisoformat(str(last)[:10])
    if last_date == now_et.date():
        return df.iloc[:-1], True
    return df, False


def compute_ohlcv_metrics(
    ticker: str,
    df: pd.DataFrame,
    meta: dict[str, Any] | None = None,
) -> MarketSnapshot | None:
    """Compute technical indicators and liquidity metrics from a daily OHLCV DataFrame."""
    if df is None or df.empty or len(df) < 2:
        return None

    frame = df.copy()
    frame.columns = [str(c).strip().title() for c in frame.columns]
    for col in ("Open", "High", "Low", "Close", "Volume"):
        if col not in frame.columns:
            return None
    frame = frame.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(frame) < 2:
        return None

    close_s = frame["Close"].astype(float)
    open_s = frame["Open"].astype(float)
    high_s = frame["High"].astype(float)
    low_s = frame["Low"].astype(float)
    vol_s = frame["Volume"].astype(float)

    latest_close = float(close_s.iloc[-1])
    prev_close = float(close_s.iloc[-2])
    latest_open = float(open_s.iloc[-1])
    gap_pct = (latest_open - prev_close) / prev_close if prev_close > 0 else 0.0

    sma20 = float(close_s.rolling(20).mean().iloc[-1]) if len(close_s) >= 20 else None
    ema20_series = close_s.ewm(span=20, adjust=False).mean()
    ema20 = float(ema20_series.iloc[-1]) if len(close_s) >= 20 else None
    sma50 = float(close_s.rolling(50).mean().iloc[-1]) if len(close_s) >= 50 else None
    sma200 = float(close_s.rolling(200).mean().iloc[-1]) if len(close_s) >= 200 else None

    # Prior N-day highs/lows (excluding today so breakouts compare close vs prior range)
    prior_high = high_s.iloc[:-1]
    prior_low = low_s.iloc[:-1]
    high_20d = float(prior_high.tail(20).max()) if len(prior_high) >= 20 else None
    low_20d = float(prior_low.tail(20).min()) if len(prior_low) >= 20 else None
    high_55d = float(prior_high.tail(55).max()) if len(prior_high) >= 55 else None
    low_50d = float(prior_low.tail(50).min()) if len(prior_low) >= 50 else None
    high_52w = float(high_s.tail(252).max()) if len(high_s) >= 20 else None
    low_52w = float(low_s.tail(252).min()) if len(low_s) >= 20 else None

    # True Range & ATR14
    prev_c = close_s.shift(1)
    tr = pd.concat(
        [
            high_s - low_s,
            (high_s - prev_c).abs(),
            (low_s - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else None

    atr_extension = None
    if sma20 is not None and atr14 is not None and atr14 > 0:
        atr_extension = (latest_close - sma20) / atr14

    avg_vol_20d = float(vol_s.tail(20).mean()) if len(vol_s) >= 20 else float(vol_s.mean())
    rvol_20d = float(vol_s.iloc[-1] / avg_vol_20d) if avg_vol_20d and avg_vol_20d > 0 else None
    dollar_vol = close_s * vol_s
    avg_dollar_vol_20d = float(dollar_vol.tail(20).mean()) if len(dollar_vol) >= 20 else float(dollar_vol.mean())

    prev_close_below_ema20 = bool(
        ema20 is not None and len(close_s) >= 2 and float(close_s.iloc[-2]) < float(ema20_series.iloc[-2])
    )

    has_lower_high_under_sma50 = False
    if sma50 is not None and len(high_s) >= 20 and latest_close < sma50:
        recent_peak = float(high_s.tail(10).max())
        prior_peak = float(high_s.tail(20).head(10).max())
        has_lower_high_under_sma50 = recent_peak < prior_peak

    stabilizing_rs = False
    if len(close_s) >= 20:
        ret_20d = (latest_close - float(close_s.iloc[-20])) / max(float(close_s.iloc[-20]), 1e-6)
        stabilizing_rs = ret_20d >= -0.02

    as_of_idx = frame.index[-1]
    as_of_str = as_of_idx.strftime("%Y-%m-%d") if hasattr(as_of_idx, "strftime") else str(as_of_idx)[:10]
    recent_ohlc = [
        {
            "date": idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10],
            "open": round(float(o), 4),
            "close": round(float(c), 4),
        }
        for idx, o, c in zip(frame.index[-15:], open_s.tail(15), close_s.tail(15))
    ]

    info = meta or {}
    return MarketSnapshot(
        ticker=ticker.upper(),
        as_of=as_of_str,
        close=round(latest_close, 4),
        prev_close=round(prev_close, 4),
        gap_pct=round(gap_pct, 4),
        sma20=round(sma20, 4) if sma20 is not None else None,
        ema20=round(ema20, 4) if ema20 is not None else None,
        sma50=round(sma50, 4) if sma50 is not None else None,
        sma200=round(sma200, 4) if sma200 is not None else None,
        high_20d=round(high_20d, 4) if high_20d is not None else None,
        low_20d=round(low_20d, 4) if low_20d is not None else None,
        high_55d=round(high_55d, 4) if high_55d is not None else None,
        low_50d=round(low_50d, 4) if low_50d is not None else None,
        high_52w=round(high_52w, 4) if high_52w is not None else None,
        low_52w=round(low_52w, 4) if low_52w is not None else None,
        atr14=round(atr14, 4) if atr14 is not None else None,
        atr_extension=round(atr_extension, 4) if atr_extension is not None else None,
        avg_vol_20d=round(avg_vol_20d, 2) if avg_vol_20d is not None else None,
        rvol_20d=round(rvol_20d, 4) if rvol_20d is not None else None,
        avg_dollar_vol_20d=round(avg_dollar_vol_20d, 2) if avg_dollar_vol_20d is not None else None,
        market_cap=info.get("market_cap"),
        float_shares=info.get("float_shares"),
        enterprise_value=info.get("enterprise_value"),
        exchange=str(info.get("exchange", "")).upper(),
        quote_type=str(info.get("quote_type", "EQUITY")).upper(),
        days_to_earnings=info.get("days_to_earnings"),
        prev_close_below_ema20=prev_close_below_ema20,
        has_lower_high_under_sma50=has_lower_high_under_sma50,
        stabilizing_rs=stabilizing_rs,
        failed_earnings_reaction=bool(info.get("failed_earnings_reaction", False)),
        dropped_in_progress_bar=bool(info.get("dropped_in_progress_bar", False)),
        recent_ohlc=recent_ohlc,
    )


_STOOQ_DISABLED = False


def fetch_stooq_ohlcv(ticker: str, timeout: float = 15.0) -> pd.DataFrame:
    """Fallback daily OHLCV loader via Stooq CSV endpoint.

    Stooq now often answers with a JavaScript browser-check page instead of CSV (fork Part B bug 7). That page is an
    anti-bot gate and is never worked around: the fallback warns once and stays off for the rest of the run."""
    global _STOOQ_DISABLED
    if _STOOQ_DISABLED:
        return pd.DataFrame()
    url = f"https://stooq.com/q/d/l/?s={ticker.lower()}.us&i=d"
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    if "Date,Open,High,Low,Close,Volume" not in resp.text:
        if "<html" in resp.text[:2000].lower() or "<script" in resp.text[:2000].lower():
            _STOOQ_DISABLED = True
            print("warning: Stooq returned a browser-check page instead of prices; the Stooq fallback is off "
                  "for this run", file=sys.stderr)
        return pd.DataFrame()
    df = pd.read_csv(io.StringIO(resp.text), parse_dates=["Date"]).set_index("Date").sort_index()
    return df.tail(260)


def _build_yf_session() -> Any:
    import os

    ca_bundle = os.environ.get("CURL_CA_BUNDLE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if not ca_bundle:
        from src.tls import configure_system_tls

        ca_bundle = configure_system_tls()
    if not ca_bundle:
        return None
    try:
        from curl_cffi import requests as curl_requests

        return curl_requests.Session(impersonate="chrome", verify=ca_bundle)
    except Exception:
        return None


def fetch_bulk_ohlcv_snapshots(
    tickers: list[str],
    exchange_map: dict[str, str] | None = None,
    period: str = "1y",
    chunk_size: int = 150,
    use_stooq_fallback: bool = False,
    chunk_pause_sec: float = 1.2,
    now: dt.datetime | None = None,
) -> dict[str, MarketSnapshot]:
    """Pass-1 bulk OHLCV fetcher: chunks tickers through yf.download with polite pacing. A run during the session
    screens on the last completed session (drop_in_progress_bar); `now` is for tests."""
    import time
    import yfinance as yf

    clean = list(dict.fromkeys(t.upper() for t in tickers if t))
    if not clean:
        return {}

    yf_session = _build_yf_session()
    exch_lookup = exchange_map or {}
    snapshots: dict[str, MarketSnapshot] = {}

    for batch_idx, start in enumerate(range(0, len(clean), max(1, chunk_size))):
        if batch_idx > 0 and chunk_pause_sec > 0:
            time.sleep(chunk_pause_sec)
        batch = clean[start : start + chunk_size]
        try:
            dl_kwargs: dict[str, Any] = {
                "tickers": batch,
                "period": period,
                "interval": "1d",
                "group_by": "ticker",
                "auto_adjust": False,
                "progress": False,
                "threads": False,
            }
            if yf_session is not None:
                dl_kwargs["session"] = yf_session
            raw = yf.download(**dl_kwargs)
        except Exception:
            raw = pd.DataFrame()

        for sym in batch:
            df = pd.DataFrame()
            if not raw.empty:
                if isinstance(raw.columns, pd.MultiIndex):
                    if sym in raw.columns.get_level_values(0):
                        df = raw[sym].dropna(how="all")
                elif len(batch) == 1:
                    df = raw.dropna(how="all")

            if df.empty and use_stooq_fallback:
                try:
                    df = fetch_stooq_ohlcv(sym)
                except Exception:
                    df = pd.DataFrame()

            df, dropped = drop_in_progress_bar(df, now)
            meta = {"exchange": exch_lookup.get(sym, ""), "quote_type": "EQUITY", "dropped_in_progress_bar": dropped}
            snap = compute_ohlcv_metrics(sym, df, meta=meta)
            if snap is not None:
                snapshots[sym] = snap

    return snapshots


def compute_market_breadth(snapshots: dict[str, MarketSnapshot]) -> dict[str, Any]:
    """Compute true U.S. equity market breadth from the Pass-1 universe snapshots (zero extra API calls)."""
    evaluated = 0
    sma50_total = sma50_above = 0
    sma200_total = sma200_above = 0
    advancers = decliners = unchanged = 0
    near_52w_high = near_52w_low = 0

    for snap in snapshots.values():
        if snap is None or snap.close is None or snap.close <= 0:
            continue
        evaluated += 1
        if snap.prev_close is not None and snap.prev_close > 0:
            if snap.close > snap.prev_close:
                advancers += 1
            elif snap.close < snap.prev_close:
                decliners += 1
            else:
                unchanged += 1
        if snap.sma50 is not None and snap.sma50 > 0:
            sma50_total += 1
            if snap.close > snap.sma50:
                sma50_above += 1
        if snap.sma200 is not None and snap.sma200 > 0:
            sma200_total += 1
            if snap.close > snap.sma200:
                sma200_above += 1
        if snap.high_52w is not None and snap.high_52w > 0 and snap.close >= 0.95 * snap.high_52w:
            near_52w_high += 1
        if snap.low_52w is not None and snap.low_52w > 0 and snap.close <= 1.05 * snap.low_52w:
            near_52w_low += 1

    pct50 = round(sma50_above / sma50_total * 100.0, 1) if sma50_total else None
    pct200 = round(sma200_above / sma200_total * 100.0, 1) if sma200_total else None
    ad_ratio = round(advancers / decliners, 2) if decliners > 0 else (float(advancers) if advancers > 0 else None)
    net_hl = near_52w_high - near_52w_low

    if pct50 is None:
        regime = "UNKNOWN"
    elif pct50 >= 60.0 and (pct200 is None or pct200 >= 55.0):
        regime = "HEALTHY"
    elif pct50 < 35.0:
        regime = "WEAK"
    elif pct50 < 48.0 and (pct200 is not None and pct200 >= 50.0):
        regime = "NARROW_FRAGILE"
    else:
        regime = "MIXED"

    return {
        "stocks_evaluated": evaluated,
        "pct_above_sma50": pct50,
        "pct_above_sma200": pct200,
        "advancers": advancers,
        "decliners": decliners,
        "unchanged": unchanged,
        "ad_ratio": ad_ratio,
        "near_52w_high_count": near_52w_high,
        "near_52w_low_count": near_52w_low,
        "net_52w_highs_minus_lows": net_hl,
        "breadth_regime": regime,
    }


def enrich_snapshot_metadata(
    snap: MarketSnapshot,
    yf_session: Any = None,
    research_cache: Any = None,
    as_of: dt.date | None = None,
) -> MarketSnapshot:
    """Pass-2 targeted metadata enrichment (market_cap, float_shares, EV, earnings) via cache then yf.Ticker."""
    if research_cache is not None:
        cached = research_cache.get_fresh_metadata(snap.ticker, max_age_days=14, today=as_of)
        if cached is not None:
            if cached.get("shares_outstanding") and snap.close and snap.close > 0:
                snap.market_cap = round(float(cached["shares_outstanding"]) * float(snap.close), 2)
            elif cached.get("market_cap") is not None:
                snap.market_cap = cached["market_cap"]
            if cached.get("float_shares") is not None:
                snap.float_shares = cached["float_shares"]
            if cached.get("enterprise_value") is not None:
                snap.enterprise_value = cached["enterprise_value"]
            if cached.get("exchange"):
                snap.exchange = str(cached["exchange"]).upper()
            if cached.get("quote_type"):
                snap.quote_type = str(cached["quote_type"]).upper()
            snap.sector = cached.get("sector") or snap.sector
            snap.industry = cached.get("industry") or snap.industry
            return snap

    import yfinance as yf

    session = yf_session if yf_session is not None else _build_yf_session()
    try:
        tk = yf.Ticker(snap.ticker, session=session) if session is not None else yf.Ticker(snap.ticker)
        info = tk.info or {}
        if info.get("marketCap") is not None:
            snap.market_cap = info.get("marketCap")
        if info.get("floatShares") is not None:
            snap.float_shares = info.get("floatShares")
        if info.get("enterpriseValue") is not None:
            snap.enterprise_value = info.get("enterpriseValue")
        if info.get("exchange"):
            snap.exchange = str(info.get("exchange")).upper()
        if info.get("quoteType"):
            snap.quote_type = str(info.get("quoteType")).upper()
        snap.sector = info.get("sector") or snap.sector
        snap.industry = info.get("industry") or snap.industry
        cal = tk.calendar
        if isinstance(cal, dict) and cal.get("Earnings Date"):
            ed = cal["Earnings Date"][0]
            if hasattr(ed, "date"):
                ed = ed.date()
            if isinstance(ed, dt.date):
                snap.days_to_earnings = (ed - dt.date.today()).days
        if research_cache is not None and (info.get("marketCap") is not None or info.get("sector")):
            research_cache.upsert_metadata(
                snap.ticker,
                {
                    "sector": info.get("sector"),
                    "industry": info.get("industry"),
                    "exchange": snap.exchange,
                    "quote_type": snap.quote_type,
                    "company_name": info.get("shortName") or info.get("longName"),
                    "float_shares": info.get("floatShares"),
                    "shares_outstanding": info.get("sharesOutstanding"),
                    "market_cap": info.get("marketCap"),
                    "enterprise_value": info.get("enterpriseValue"),
                },
                today=as_of,
            )
    except Exception:
        pass
    return snap


def fetch_batch_market_snapshots(
    tickers: list[str],
    period: str = "1y",
) -> dict[str, MarketSnapshot]:
    """Fetch OHLCV & full metadata for a small list (used by --smoke and --tickers)."""
    snaps = fetch_bulk_ohlcv_snapshots(
        tickers,
        period=period,
        chunk_size=100,
        use_stooq_fallback=True,
    )
    yf_session = _build_yf_session()
    for sym, snap in snaps.items():
        if sym not in {"SPY", "IWM"}:
            enrich_snapshot_metadata(snap, yf_session=yf_session)
    return snaps


class MarketCacheStore:
    """SQLite cache (`data/market_cache.db`) storing ingested snapshots per run date."""

    def __init__(self, db_path: Path = CACHE_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_snapshots (
                    run_date TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_date, ticker)
                )
                """
            )
            conn.commit()

    def upsert_record(self, run_date: str, ticker: str, payload: dict[str, Any]) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_snapshots (run_date, ticker, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_date, ticker) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (run_date, ticker.upper(), json.dumps(payload), now),
            )
            conn.commit()

    def prune(self, keep_days: int, today: dt.date | None = None) -> int:
        """Delete snapshot rows for run dates older than `keep_days` calendar days (fork Part B bug 6: the cache grew
        about 1.9 MB per run day with nothing deleting it). Returns the rows removed; VACUUMs when any were."""
        cutoff = ((today or dt.date.today()) - dt.timedelta(days=keep_days)).isoformat()
        with self._connect() as conn:
            n = conn.execute("DELETE FROM daily_snapshots WHERE run_date < ?", (cutoff,)).rowcount
        if n:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("VACUUM")
            finally:
                conn.close()
        return int(n or 0)

    def load_records(self, run_date: str) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ticker, payload_json FROM daily_snapshots WHERE run_date = ?",
                (run_date,),
            ).fetchall()
        return {ticker: json.loads(blob) for ticker, blob in rows}
