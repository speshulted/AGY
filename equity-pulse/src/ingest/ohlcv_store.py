"""Incremental local OHLCV bar store (`data/ohlcv_bars.db`) with split detection and earnings-move sizing.

Reduces daily Yahoo Finance Pass-1 bandwidth by storing ~1 year of daily OHLCV bars locally:
- Cold tickers (missing or < `min_warm_bars`) fetch `period="1y"`.
- Warm tickers (recent local history) fetch only `period="5d"` and merge new bars.
- Split / dividend restatement guard: if any overlapping bar close diverges by >0.5%
  from stored history, that ticker automatically receives a clean `period="1y"` replacement.
- Strictly local historical earnings-move sizing (`compute_earnings_move_stats`) uses
  stored OHLCV bars + `earnings_history` dates with zero extra network calls.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from src.config import DATA_DIR
from src.ingest.market_data import (
    MarketSnapshot,
    compute_ohlcv_metrics,
    drop_in_progress_bar,
)

DEFAULT_OHLCV_DB_PATH = DATA_DIR / "ohlcv_bars.db"


class OhlcvBarStore:
    """Persistent local SQLite store for split-adjusted daily OHLCV bars."""

    def __init__(self, db_path: Path = DEFAULT_OHLCV_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_bars (
                    ticker TEXT NOT NULL,
                    bar_date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    PRIMARY KEY (ticker, bar_date)
                );

                CREATE INDEX IF NOT EXISTS idx_daily_bars_ticker_date
                    ON daily_bars (ticker, bar_date);

                CREATE TABLE IF NOT EXISTS ticker_sync_state (
                    ticker TEXT PRIMARY KEY,
                    last_bar_date TEXT NOT NULL,
                    bar_count INTEGER NOT NULL,
                    last_sync_date TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def get_sync_states(self, tickers: list[str] | None = None) -> dict[str, dict[str, Any]]:
        """Return `{TICKER: {last_bar_date, bar_count, last_sync_date}}`."""
        with self._connect() as conn:
            if tickers is None:
                rows = conn.execute(
                    "SELECT ticker, last_bar_date, bar_count, last_sync_date FROM ticker_sync_state"
                ).fetchall()
            else:
                syms = [t.upper().strip() for t in tickers if t and t.strip()]
                if not syms:
                    return {}
                out: dict[str, dict[str, Any]] = {}
                for i in range(0, len(syms), 500):
                    chunk = syms[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT ticker, last_bar_date, bar_count, last_sync_date "
                        f"FROM ticker_sync_state WHERE ticker IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for r in rows:
                        out[r[0]] = {"last_bar_date": r[1], "bar_count": int(r[2]), "last_sync_date": r[3]}
                return out
        return {
            r[0]: {"last_bar_date": r[1], "bar_count": int(r[2]), "last_sync_date": r[3]}
            for r in rows
        }

    def has_split_or_restatement(
        self,
        ticker: str,
        incoming_df: pd.DataFrame,
        *,
        tolerance: float = 0.005,
    ) -> bool:
        """Return True if any overlapping bar date diverges from stored close beyond `tolerance` (e.g. stock split)."""
        rows = _normalize_bars(incoming_df)
        if not rows:
            return False
        sym = ticker.upper().strip()
        dates = [r[0] for r in rows]
        placeholders = ",".join("?" for _ in dates)
        with self._connect() as conn:
            stored = dict(
                conn.execute(
                    f"SELECT bar_date, close FROM daily_bars WHERE ticker = ? AND bar_date IN ({placeholders})",
                    [sym, *dates],
                ).fetchall()
            )
        for bar_date, _o, _h, _l, new_close, _v in rows:
            old_close = stored.get(bar_date)
            if old_close is None or old_close <= 0 or new_close <= 0:
                continue
            if abs(new_close / float(old_close) - 1.0) > tolerance:
                return True
        return False

    def upsert_bars(
        self,
        ticker: str,
        df: pd.DataFrame,
        *,
        sync_date: dt.date | None = None,
    ) -> int:
        """Merge bars for `ticker` into `daily_bars` and update `ticker_sync_state`."""
        rows = _normalize_bars(df)
        if not rows:
            return 0
        sym = ticker.upper().strip()
        stamp = (sync_date or dt.date.today()).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO daily_bars (ticker, bar_date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, bar_date) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume
                """,
                [(sym, d, o, h, l, c, v) for (d, o, h, l, c, v) in rows],
            )
            stat = conn.execute(
                "SELECT MAX(bar_date), COUNT(*) FROM daily_bars WHERE ticker = ?",
                (sym,),
            ).fetchone()
            if stat and stat[0]:
                conn.execute(
                    """
                    INSERT INTO ticker_sync_state (ticker, last_bar_date, bar_count, last_sync_date)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        last_bar_date = excluded.last_bar_date,
                        bar_count = excluded.bar_count,
                        last_sync_date = excluded.last_sync_date
                    """,
                    (sym, stat[0], int(stat[1]), stamp),
                )
            conn.commit()
        return len(rows)

    def replace_bars(
        self,
        ticker: str,
        df: pd.DataFrame,
        *,
        sync_date: dt.date | None = None,
    ) -> int:
        """Atomically replace all stored bars for `ticker` (used after split or restatement)."""
        rows = _normalize_bars(df)
        if not rows:
            return 0
        sym = ticker.upper().strip()
        stamp = (sync_date or dt.date.today()).isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM daily_bars WHERE ticker = ?", (sym,))
            conn.executemany(
                """
                INSERT INTO daily_bars (ticker, bar_date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [(sym, d, o, h, l, c, v) for (d, o, h, l, c, v) in rows],
            )
            conn.execute(
                """
                INSERT INTO ticker_sync_state (ticker, last_bar_date, bar_count, last_sync_date)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    last_bar_date = excluded.last_bar_date,
                    bar_count = excluded.bar_count,
                    last_sync_date = excluded.last_sync_date
                """,
                (sym, rows[-1][0], len(rows), stamp),
            )
            conn.commit()
        return len(rows)

    def load_bars_df(self, ticker: str, *, limit: int = 320) -> pd.DataFrame:
        """Load up to `limit` most recent daily bars for `ticker`, oldest first."""
        sym = ticker.upper().strip()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT bar_date, open, high, low, close, volume
                FROM (
                    SELECT bar_date, open, high, low, close, volume
                    FROM daily_bars
                    WHERE ticker = ?
                    ORDER BY bar_date DESC
                    LIMIT ?
                ) sub
                ORDER BY bar_date ASC
                """,
                (sym, int(limit)),
            ).fetchall()
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
        df["Date"] = pd.to_datetime(df["Date"])
        return df.set_index("Date")

    def prune_old_bars(self, *, keep_days: int = 450, today: dt.date | None = None) -> int:
        """Delete daily bars older than `keep_days` calendar days to keep the SQLite file compact."""
        cutoff = ((today or dt.date.today()) - dt.timedelta(days=int(keep_days))).isoformat()
        with self._connect() as conn:
            removed = conn.execute("DELETE FROM daily_bars WHERE bar_date < ?", (cutoff,)).rowcount
            conn.commit()
        return int(removed or 0)


def _normalize_bars(df: pd.DataFrame) -> list[tuple[str, float, float, float, float, float]]:
    """Extract clean `(YYYY-MM-DD, open, high, low, close, volume)` tuples sorted ascending."""
    if df is None or df.empty:
        return []
    frame = df.copy()
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame.columns = [str(c).strip().title() for c in frame.columns]
    for col in ("Open", "High", "Low", "Close", "Volume"):
        if col not in frame.columns:
            return []
    frame = frame.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if frame.empty:
        return []
    out: list[tuple[str, float, float, float, float, float]] = []
    for idx, row in frame.iterrows():
        d_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
        if len(d_str) != 10:
            continue
        try:
            o = float(row["Open"])
            h = float(row["High"])
            l = float(row["Low"])
            c = float(row["Close"])
            v = float(row["Volume"])
        except (TypeError, ValueError):
            continue
        if any(x != x for x in (o, h, l, c, v)) or c <= 0:
            continue
        out.append((d_str, o, h, l, c, max(0.0, v)))
    out.sort(key=lambda r: r[0])
    return out


def _default_yf_chunk_download(tickers: list[str], period: str) -> dict[str, pd.DataFrame]:
    """Download OHLCV DataFrames for a ticker chunk via `yfinance.download`."""
    import yfinance as yf

    if not tickers:
        return {}
    raw = yf.download(
        tickers=tickers,
        period=period,
        interval="1d",
        group_by="ticker",
        auto_adjust=True,
        threads=True,
        progress=False,
    )
    if raw is None or raw.empty:
        return {}
    out: dict[str, pd.DataFrame] = {}
    if len(tickers) == 1 and not isinstance(raw.columns, pd.MultiIndex):
        out[tickers[0]] = raw.dropna(how="all")
        return out
    avail = set(raw.columns.get_level_values(0)) if isinstance(raw.columns, pd.MultiIndex) else set()
    for sym in tickers:
        if sym in avail:
            sub = raw[sym].dropna(how="all")
            if not sub.empty:
                out[sym] = sub
    return out


def fetch_incremental_ohlcv_snapshots(
    tickers: list[str],
    store: OhlcvBarStore,
    *,
    exchange_map: dict[str, str] | None = None,
    chunk_size: int = 150,
    cold_period: str = "1y",
    delta_period: str = "5d",
    min_warm_bars: int = 180,
    max_stale_days: int = 14,
    as_of: dt.date | None = None,
    now: dt.datetime | None = None,
    downloader: Callable[[list[str], str], dict[str, pd.DataFrame]] | None = None,
) -> tuple[dict[str, MarketSnapshot], dict[str, int]]:
    """Fetch OHLCV incrementally using `store`, handling splits and returning `(snapshots, stats)`."""
    syms = list(dict.fromkeys(t.upper().strip() for t in tickers if t and t.strip()))
    ref_date = as_of or dt.date.today()
    exch = exchange_map or {}
    dl = downloader or _default_yf_chunk_download

    states = store.get_sync_states(syms)
    warm_tickers: list[str] = []
    cold_tickers: list[str] = []

    for sym in syms:
        st = states.get(sym)
        if st and st["bar_count"] >= min_warm_bars:
            try:
                last_d = dt.date.fromisoformat(st["last_bar_date"][:10])
                if (ref_date - last_d).days <= max_stale_days:
                    warm_tickers.append(sym)
                    continue
            except ValueError:
                pass
        cold_tickers.append(sym)

    dropped_flags: dict[str, bool] = {}
    split_refresh: list[str] = []

    # 1. Warm tickers: fast 5-day delta download + split/restatement check
    for i in range(0, len(warm_tickers), chunk_size):
        chunk = warm_tickers[i : i + chunk_size]
        try:
            frames = dl(chunk, delta_period)
        except Exception:
            frames = {}
        for sym, df in frames.items():
            clean_df, dropped = drop_in_progress_bar(df, now)
            if dropped:
                dropped_flags[sym] = True
            if clean_df is None or clean_df.empty:
                continue
            if store.has_split_or_restatement(sym, clean_df):
                split_refresh.append(sym)
            else:
                store.upsert_bars(sym, clean_df, sync_date=ref_date)

    # 2. Cold tickers + any split-adjusted tickers: full 1-year clean load
    full_queue = list(dict.fromkeys(cold_tickers + split_refresh))
    split_set = set(split_refresh)
    for i in range(0, len(full_queue), chunk_size):
        chunk = full_queue[i : i + chunk_size]
        try:
            frames = dl(chunk, cold_period)
        except Exception:
            frames = {}
        for sym, df in frames.items():
            clean_df, dropped = drop_in_progress_bar(df, now)
            if dropped:
                dropped_flags[sym] = True
            if clean_df is None or clean_df.empty:
                continue
            if sym in split_set:
                store.replace_bars(sym, clean_df, sync_date=ref_date)
            else:
                store.upsert_bars(sym, clean_df, sync_date=ref_date)

    # 3. Build identical MarketSnapshot objects purely from local SQLite bars
    snapshots: dict[str, MarketSnapshot] = {}
    for sym in syms:
        df = store.load_bars_df(sym, limit=320)
        if df.empty or len(df) < 2:
            continue
        snap = compute_ohlcv_metrics(sym, df, meta={"exchange": exch.get(sym, "")})
        if snap is not None:
            snap.dropped_in_progress_bar = dropped_flags.get(sym, False)
            snapshots[sym] = snap

    stats = {
        "requested": len(syms),
        "warm_delta_count": len(warm_tickers),
        "cold_full_count": len(cold_tickers),
        "split_refresh_count": len(split_refresh),
        "snapshots_built": len(snapshots),
    }
    return snapshots, stats


def compute_earnings_move_stats(
    store: OhlcvBarStore,
    ticker: str,
    earnings_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute historical 1-day post-earnings move statistics purely from local bars + stored earnings dates."""
    empty: dict[str, Any] = {
        "events_measured": 0,
        "avg_abs_move_pct": None,
        "max_abs_move_pct": None,
        "last_move_pct": None,
        "up_count": 0,
        "down_count": 0,
        "summary": None,
    }
    if not earnings_rows:
        return empty
    df = store.load_bars_df(ticker, limit=400)
    if df.empty or len(df) < 5:
        return empty

    dates = [ts.strftime("%Y-%m-%d") for ts in df.index]
    closes = [float(c) for c in df["Close"].tolist()]

    moves: list[tuple[str, float]] = []
    seen_dates: set[str] = set()
    for row in earnings_rows:
        rdate = str(row.get("report_date") or "").strip()[:10]
        if len(rdate) != 10 or rdate in seen_dates:
            continue
        seen_dates.add(rdate)
        hour = str(row.get("report_hour") or "").strip().lower()
        # Reaction bar: next trading day after AMC report, else first bar on/after report date
        idx = None
        for i, d in enumerate(dates):
            if (d > rdate) if hour == "amc" else (d >= rdate):
                idx = i
                break
        if idx is None or idx == 0:
            continue
        prev_c = closes[idx - 1]
        react_c = closes[idx]
        if prev_c > 0:
            pct = round((react_c / prev_c - 1.0) * 100.0, 2)
            moves.append((dates[idx], pct))

    if not moves:
        return empty

    moves.sort(key=lambda x: x[0])
    pcts = [m[1] for m in moves]
    abs_pcts = [abs(p) for p in pcts]
    avg_abs = round(sum(abs_pcts) / len(abs_pcts), 2)
    max_abs = round(max(abs_pcts), 2)
    last_move = pcts[-1]
    up_cnt = sum(1 for p in pcts if p > 0)
    down_cnt = sum(1 for p in pcts if p < 0)

    return {
        "events_measured": len(moves),
        "avg_abs_move_pct": avg_abs,
        "max_abs_move_pct": max_abs,
        "last_move_pct": last_move,
        "up_count": up_cnt,
        "down_count": down_cnt,
        "summary": (
            f"{len(moves)} past reports: avg abs move {avg_abs:.1f}% "
            f"(max {max_abs:.1f}%, last {last_move:+.1f}%, {up_cnt}W/{down_cnt}L)"
        ),
    }
