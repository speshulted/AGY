"""Persistent local SQLite research cache (`data/research_cache.db`).

Never pruned by `market_cache.db`'s 45-day retention cleanup. Stores low-churn,
immutable, or cumulative datasets across runs (and GitHub Actions `actions/cache@v4`):
- `earnings_history`: multi-quarter EPS actual/estimate/surprise + report dates
- `ticker_metadata`: Yahoo company profile/float/sector metadata (14-day TTL)
- `lazy_prices_cache`: YoY 10-Q/10-K text-diff scores keyed by `(cik, cur_acc, pri_acc)`
- `iv_history`: daily ATM IV snapshots for 252-day IV Rank / IV Percentile
- `macro_history`: daily FRED macro series (`DGS10`, `BAMLH0A0HYM2`, `T10Y2Y`, `DTWEXBGS`)
- `sec_form4_cache`: immutable parsed Form 4 transactions keyed by SEC accession number
- `sec_companyfacts_cache`: extracted XBRL fundamentals keyed by `(cik, latest_10qk_acc)`
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

from src.config import RESEARCH_CACHE_DB_PATH


class ResearchCache:
    """Persistent SQLite store for cumulative historical and low-churn research data."""

    def __init__(self, db_path: Path = RESEARCH_CACHE_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS earnings_history (
                    ticker TEXT NOT NULL,
                    period_date TEXT NOT NULL,
                    report_date TEXT,
                    eps_actual REAL,
                    eps_estimate REAL,
                    surprise_pct REAL,
                    report_hour TEXT,
                    source TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, period_date)
                );

                CREATE INDEX IF NOT EXISTS idx_earnings_ticker_report
                    ON earnings_history (ticker, report_date);

                CREATE TABLE IF NOT EXISTS ticker_metadata (
                    ticker TEXT PRIMARY KEY,
                    sector TEXT,
                    industry TEXT,
                    exchange TEXT,
                    quote_type TEXT,
                    company_name TEXT,
                    float_shares REAL,
                    shares_outstanding REAL,
                    market_cap REAL,
                    enterprise_value REAL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lazy_prices_cache (
                    cik INTEGER NOT NULL,
                    current_accession TEXT NOT NULL,
                    prior_accession TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (cik, current_accession, prior_accession)
                );

                CREATE TABLE IF NOT EXISTS iv_history (
                    ticker TEXT NOT NULL,
                    obs_date TEXT NOT NULL,
                    atm_iv REAL NOT NULL,
                    source TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, obs_date)
                );

                CREATE TABLE IF NOT EXISTS macro_history (
                    series_id TEXT NOT NULL,
                    obs_date TEXT NOT NULL,
                    value REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (series_id, obs_date)
                );

                CREATE TABLE IF NOT EXISTS sec_form4_cache (
                    accession TEXT PRIMARY KEY,
                    filing_url TEXT,
                    parsed_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sec_companyfacts_cache (
                    cik INTEGER PRIMARY KEY,
                    latest_10qk_accession TEXT NOT NULL,
                    fundamentals_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    # --- Earnings History -----------------------------------------------------------------------

    def upsert_earnings(self, ticker: str, rows: list[dict[str, Any]]) -> int:
        """Upsert quarterly earnings records without overwriting non-null fields with nulls."""
        sym = ticker.upper().strip()
        if not sym or not rows:
            return 0
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        written = 0
        with self._connect() as conn:
            for row in rows:
                period = str(row.get("period_date") or row.get("report_date") or "").strip()[:10]
                if len(period) != 10:
                    continue
                report_date = str(row.get("report_date") or "").strip()[:10] or None
                eps_actual = _opt_float(row.get("eps_actual"))
                eps_estimate = _opt_float(row.get("eps_estimate"))
                surprise_pct = _opt_float(row.get("surprise_pct"))
                if surprise_pct is None and eps_actual is not None and eps_estimate not in (None, 0):
                    surprise_pct = round((eps_actual - eps_estimate) / abs(eps_estimate) * 100.0, 2)
                report_hour = str(row.get("report_hour") or "").strip() or None
                source = str(row.get("source") or "").strip() or None
                conn.execute(
                    """
                    INSERT INTO earnings_history (
                        ticker, period_date, report_date, eps_actual, eps_estimate,
                        surprise_pct, report_hour, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ticker, period_date) DO UPDATE SET
                        report_date = COALESCE(excluded.report_date, earnings_history.report_date),
                        eps_actual = COALESCE(excluded.eps_actual, earnings_history.eps_actual),
                        eps_estimate = COALESCE(excluded.eps_estimate, earnings_history.eps_estimate),
                        surprise_pct = COALESCE(excluded.surprise_pct, earnings_history.surprise_pct),
                        report_hour = COALESCE(excluded.report_hour, earnings_history.report_hour),
                        source = COALESCE(excluded.source, earnings_history.source),
                        updated_at = excluded.updated_at
                    """,
                    (sym, period, report_date, eps_actual, eps_estimate, surprise_pct, report_hour, source, now),
                )
                written += 1
            conn.commit()
        return written

    def get_earnings_history(self, ticker: str, limit: int = 8) -> list[dict[str, Any]]:
        """Return stored earnings rows for `ticker`, newest first."""
        sym = ticker.upper().strip()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT period_date, report_date, eps_actual, eps_estimate, surprise_pct, report_hour, source
                FROM earnings_history
                WHERE ticker = ?
                ORDER BY COALESCE(report_date, period_date) DESC, period_date DESC
                LIMIT ?
                """,
                (sym, int(limit)),
            ).fetchall()
        return [
            {
                "period_date": r[0],
                "report_date": r[1],
                "eps_actual": r[2],
                "eps_estimate": r[3],
                "surprise_pct": r[4],
                "report_hour": r[5],
                "source": r[6],
            }
            for r in rows
        ]

    def summarize_earnings_persistence(self, ticker: str, as_of: dt.date) -> dict[str, Any]:
        """Compute past report summary, upcoming report, and consecutive EPS beat streak from local DB."""
        rows = self.get_earnings_history(ticker, limit=12)
        as_of_iso = as_of.isoformat()
        upcoming: list[dict[str, Any]] = []
        past: list[dict[str, Any]] = []
        for r in rows:
            eff_date = r["report_date"] or r["period_date"]
            if eff_date > as_of_iso or (eff_date == as_of_iso and r["eps_actual"] is None):
                upcoming.append(r)
            else:
                past.append(r)

        # Past rows newest first (already sorted desc), upcoming soonest first
        upcoming.sort(key=lambda x: x["report_date"] or x["period_date"])

        out: dict[str, Any] = {
            "quarters_tracked": len(past),
            "beat_streak": 0,
            "beats_in_last_4": 0,
            "avg_surprise_pct_4q": None,
        }
        if upcoming:
            nxt = upcoming[0]
            nd_str = nxt["report_date"] or nxt["period_date"]
            try:
                nd = dt.date.fromisoformat(nd_str)
                out["next_earnings_date"] = nd_str
                out["next_earnings_hour"] = nxt.get("report_hour")
                out["days_to_earnings"] = (nd - as_of).days
            except ValueError:
                pass

        if past:
            latest = past[0]
            out["last_earnings_date"] = latest["report_date"] or latest["period_date"]
            out["last_earnings_hour"] = latest.get("report_hour")
            out["last_eps_actual"] = latest.get("eps_actual")
            out["last_eps_estimate"] = latest.get("eps_estimate")
            out["last_eps_surprise_pct"] = latest.get("surprise_pct")

            scored = [p for p in past if p.get("surprise_pct") is not None]
            streak = 0
            for p in scored:
                if float(p["surprise_pct"]) > 0:
                    streak += 1
                else:
                    break
            last4 = scored[:4]
            out["beat_streak"] = streak
            out["beats_in_last_4"] = sum(1 for p in last4 if float(p["surprise_pct"]) > 0)
            if last4:
                out["avg_surprise_pct_4q"] = round(sum(float(p["surprise_pct"]) for p in last4) / len(last4), 2)
        return out

    # --- Yahoo Ticker Metadata Cache (14-day TTL) -----------------------------------------------

    def get_fresh_metadata(
        self,
        ticker: str,
        *,
        max_age_days: int = 14,
        today: dt.date | None = None,
    ) -> dict[str, Any] | None:
        sym = ticker.upper().strip()
        ref = today or dt.date.today()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT sector, industry, exchange, quote_type, company_name,
                       float_shares, shares_outstanding, market_cap, enterprise_value, updated_at
                FROM ticker_metadata WHERE ticker = ?
                """,
                (sym,),
            ).fetchone()
        if not row:
            return None
        try:
            updated_date = dt.date.fromisoformat(str(row[9])[:10])
        except ValueError:
            return None
        if (ref - updated_date).days > max_age_days:
            return None
        return {
            "sector": row[0],
            "industry": row[1],
            "exchange": row[2],
            "quote_type": row[3],
            "company_name": row[4],
            "float_shares": row[5],
            "shares_outstanding": row[6],
            "market_cap": row[7],
            "enterprise_value": row[8],
            "updated_at": row[9],
        }

    def upsert_metadata(self, ticker: str, data: dict[str, Any], *, today: dt.date | None = None) -> None:
        sym = ticker.upper().strip()
        if not sym or not data:
            return
        stamp = (today or dt.date.today()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ticker_metadata (
                    ticker, sector, industry, exchange, quote_type, company_name,
                    float_shares, shares_outstanding, market_cap, enterprise_value, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    sector = COALESCE(excluded.sector, ticker_metadata.sector),
                    industry = COALESCE(excluded.industry, ticker_metadata.industry),
                    exchange = COALESCE(excluded.exchange, ticker_metadata.exchange),
                    quote_type = COALESCE(excluded.quote_type, ticker_metadata.quote_type),
                    company_name = COALESCE(excluded.company_name, ticker_metadata.company_name),
                    float_shares = COALESCE(excluded.float_shares, ticker_metadata.float_shares),
                    shares_outstanding = COALESCE(excluded.shares_outstanding, ticker_metadata.shares_outstanding),
                    market_cap = COALESCE(excluded.market_cap, ticker_metadata.market_cap),
                    enterprise_value = COALESCE(excluded.enterprise_value, ticker_metadata.enterprise_value),
                    updated_at = excluded.updated_at
                """,
                (
                    sym,
                    data.get("sector"),
                    data.get("industry"),
                    data.get("exchange"),
                    data.get("quote_type"),
                    data.get("company_name"),
                    _opt_float(data.get("float_shares")),
                    _opt_float(data.get("shares_outstanding")),
                    _opt_float(data.get("market_cap")),
                    _opt_float(data.get("enterprise_value")),
                    stamp,
                ),
            )
            conn.commit()

    # --- Lazy Prices Diff Cache -----------------------------------------------------------------

    def get_lazy_prices(self, cik: int, current_accession: str, prior_accession: str) -> dict[str, Any] | None:
        if not current_accession or not prior_accession:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT result_json FROM lazy_prices_cache
                WHERE cik = ? AND current_accession = ? AND prior_accession = ?
                """,
                (int(cik), current_accession, prior_accession),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
            if isinstance(data, dict):
                data["cached"] = True
                return data
        except json.JSONDecodeError:
            return None
        return None

    def put_lazy_prices(
        self,
        cik: int,
        current_accession: str,
        prior_accession: str,
        result: dict[str, Any],
    ) -> None:
        if not current_accession or not prior_accession or not result.get("available"):
            return
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lazy_prices_cache (cik, current_accession, prior_accession, result_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cik, current_accession, prior_accession) DO UPDATE SET
                    result_json = excluded.result_json,
                    updated_at = excluded.updated_at
                """,
                (int(cik), current_accession, prior_accession, json.dumps(result), now),
            )
            conn.commit()

    # --- 252-Day IV Rank / Percentile History ---------------------------------------------------

    def record_iv(self, ticker: str, obs_date: dt.date | str, atm_iv: float, source: str = "schwab") -> None:
        sym = ticker.upper().strip()
        val = _opt_float(atm_iv)
        if not sym or val is None or val <= 0:
            return
        d_str = obs_date.isoformat() if isinstance(obs_date, dt.date) else str(obs_date)[:10]
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO iv_history (ticker, obs_date, atm_iv, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ticker, obs_date) DO UPDATE SET
                    atm_iv = excluded.atm_iv,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (sym, d_str, round(val, 6), source, now),
            )
            conn.commit()

    def compute_iv_rank(
        self,
        ticker: str,
        current_iv: float | None,
        as_of: dt.date,
        *,
        window_days: int = 365,
        min_observations: int = 5,
    ) -> dict[str, Any]:
        sym = ticker.upper().strip()
        cutoff = (as_of - dt.timedelta(days=window_days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT atm_iv FROM iv_history
                WHERE ticker = ? AND obs_date >= ? AND obs_date <= ?
                ORDER BY obs_date ASC
                """,
                (sym, cutoff, as_of.isoformat()),
            ).fetchall()
        vals = [float(r[0]) for r in rows if r[0] is not None and float(r[0]) > 0]
        out: dict[str, Any] = {
            "iv_observations": len(vals),
            "iv_52w_low": round(min(vals), 4) if vals else None,
            "iv_52w_high": round(max(vals), 4) if vals else None,
            "iv_rank_pct": None,
            "iv_percentile_pct": None,
        }
        cur = _opt_float(current_iv)
        if cur is None or len(vals) < min_observations:
            return out
        lo, hi = min(vals), max(vals)
        if hi > lo:
            out["iv_rank_pct"] = round(max(0.0, min(100.0, (cur - lo) / (hi - lo) * 100.0)), 1)
        below = sum(1 for v in vals if v <= cur)
        out["iv_percentile_pct"] = round(below / len(vals) * 100.0, 1)
        return out

    # --- FRED Macro Series History --------------------------------------------------------------

    def record_macro(self, series_id: str, obs_date: dt.date | str, value: float) -> None:
        sid = series_id.upper().strip()
        val = _opt_float(value)
        if not sid or val is None:
            return
        d_str = obs_date.isoformat() if isinstance(obs_date, dt.date) else str(obs_date)[:10]
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO macro_history (series_id, obs_date, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(series_id, obs_date) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (sid, d_str, round(val, 6), now),
            )
            conn.commit()

    def macro_percentile(
        self,
        series_id: str,
        current_value: float | None,
        as_of: dt.date,
        *,
        window_days: int = 365,
        min_observations: int = 5,
    ) -> dict[str, Any]:
        sid = series_id.upper().strip()
        cutoff = (as_of - dt.timedelta(days=window_days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT value FROM macro_history
                WHERE series_id = ? AND obs_date >= ? AND obs_date <= ?
                ORDER BY obs_date ASC
                """,
                (sid, cutoff, as_of.isoformat()),
            ).fetchall()
        vals = [float(r[0]) for r in rows if r[0] is not None]
        out: dict[str, Any] = {
            "observations": len(vals),
            "min_1y": round(min(vals), 4) if vals else None,
            "max_1y": round(max(vals), 4) if vals else None,
            "percentile_1y": None,
        }
        cur = _opt_float(current_value)
        if cur is None or len(vals) < min_observations:
            return out
        below = sum(1 for v in vals if v <= cur)
        out["percentile_1y"] = round(below / len(vals) * 100.0, 1)
        return out

    # --- Immutable SEC Form 4 & XBRL Companyfacts Cache -----------------------------------------

    def get_form4(self, accession: str) -> list[dict[str, Any]] | None:
        acc = accession.strip()
        if not acc:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT parsed_json FROM sec_form4_cache WHERE accession = ?",
                (acc,),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            return None

    def put_form4(self, accession: str, filing_url: str, transactions: list[dict[str, Any]]) -> None:
        acc = accession.strip()
        if not acc:
            return
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sec_form4_cache (accession, filing_url, parsed_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(accession) DO UPDATE SET
                    filing_url = excluded.filing_url,
                    parsed_json = excluded.parsed_json,
                    updated_at = excluded.updated_at
                """,
                (acc, filing_url, json.dumps(transactions), now),
            )
            conn.commit()

    def get_companyfacts_fundamentals(self, cik: int, latest_10qk_accession: str) -> dict[str, Any] | None:
        if not latest_10qk_accession:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT fundamentals_json FROM sec_companyfacts_cache
                WHERE cik = ? AND latest_10qk_accession = ?
                """,
                (int(cik), latest_10qk_accession),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None

    def put_companyfacts_fundamentals(
        self,
        cik: int,
        latest_10qk_accession: str,
        fundamentals_dict: dict[str, Any],
    ) -> None:
        if not latest_10qk_accession or not fundamentals_dict:
            return
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sec_companyfacts_cache (cik, latest_10qk_accession, fundamentals_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cik) DO UPDATE SET
                    latest_10qk_accession = excluded.latest_10qk_accession,
                    fundamentals_json = excluded.fundamentals_json,
                    updated_at = excluded.updated_at
                """,
                (int(cik), latest_10qk_accession, json.dumps(fundamentals_dict), now),
            )
            conn.commit()


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if f != f else f
    except (TypeError, ValueError):
        return None
