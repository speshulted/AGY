"""Local-first Catalyst Intelligence store (`data/catalyst_intel.db`).

Closes Phase 2 & Phase 3 caching/signal gaps without modifying existing `research_cache.db` schemas:
1. Cached Finnhub Company News (`company_news_cache`, same-day TTL) with deterministic catalyst tags.
2. Permanent SEC 8-K Plain-Text Excerpt & Catalyst Classifier (`sec_8k_summary_cache`, keyed by accession)
   with strict SSRF allowlisting (`https://www.sec.gov/Archives/edgar/data/...` only).
3. Cached Yahoo EPS Revision Trend (`eps_revision_history`, 3-day TTL + multi-week velocity tracking).
4. Permanent SEC 13D/13G Activist & >5% Institutional Stakes (`sec_activist_stakes`, extracted from
   already-fetched SEC `submissions` JSON with zero extra paid APIs).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from src.config import DATA_DIR

DEFAULT_CATALYST_DB_PATH = DATA_DIR / "catalyst_intel.db"

_TAG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("M&A_BUYOUT", re.compile(r"\b(acquir\w+|acquisition|merger|buyout|takeover|tender offer)\b", re.I)),
    (
        "OFFERING_DILUTION",
        re.compile(r"\b(secondary offering|public offering|at-the-market|registered direct|convertible notes|shelf)\b", re.I),
    ),
    ("GUIDANCE_RAISE", re.compile(r"\b(raises? guidance|raised outlook|above consensus|upside guidance|boosts? forecast)\b", re.I)),
    ("GUIDANCE_CUT", re.compile(r"\b(lowers? guidance|cuts? outlook|below consensus|withdraws? guidance|misses? estimates)\b", re.I)),
    ("CONTRACT_WIN", re.compile(r"\b(contract award|multi-year agreement|partnership|dod contract|selected by|awarded)\b", re.I)),
    ("FDA_REGULATORY", re.compile(r"\b(fda|phase [123]|clinical trial|pdufa|clearance|approval|complete response letter)\b", re.I)),
    ("LITIGATION_INVESTIGATION", re.compile(r"\b(subpoena|sec investigation|class action|lawsuit|settlement|doj|restatement)\b", re.I)),
    ("EXEC_CHANGE", re.compile(r"\b(ceo resign\w*|cfo resign\w*|appointed chief|steps down|departure of|chief executive officer)\b", re.I)),
    ("BUYBACK_DIVIDEND", re.compile(r"\b(share repurchase|buyback|special dividend|increases? dividend)\b", re.I)),
    ("EARNINGS_RESULTS", re.compile(r"\b(quarterly results|financial results|earnings release|fiscal quarter|eps|revenue grew)\b", re.I)),
]

_WS_RE = re.compile(r"\s+")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ANGLE_RE = re.compile(r"[<>]")

ACTIVIST_FORMS = {"SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A"}
PASSIVE_LARGE_FORMS = {"SC 13G", "SC 13G/A", "SCHEDULE 13G", "SCHEDULE 13G/A"}
ALL_STAKE_FORMS = ACTIVIST_FORMS | PASSIVE_LARGE_FORMS


def classify_catalyst_tags(text: str) -> list[str]:
    """Deterministically tag key equity catalysts present in a headline or SEC 8-K excerpt."""
    if not text:
        return []
    return [tag for tag, pat in _TAG_PATTERNS if pat.search(text)]


def _sanitize_text(text: str, *, max_chars: int = 800) -> str:
    """Strip ASCII control chars, angle brackets, and excess whitespace from untrusted external text."""
    if not text:
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", str(text))
    cleaned = _ANGLE_RE.sub("", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return cleaned[:max_chars]


def _sanitize_http_url(url: str | None) -> str:
    """Allow only `http://` or `https://` URLs with a hostname; reject `javascript:`/`data:` URIs."""
    if not url or not isinstance(url, str):
        return ""
    raw = _CTRL_CHARS_RE.sub("", url).strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return raw


def is_allowed_sec_doc_url(url: str) -> bool:
    """Strict SSRF allowlist: only HTTPS `www.sec.gov/Archives/edgar/data/...` URLs with no traversal or query."""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        return False
    if (parsed.hostname or "").lower() != "www.sec.gov":
        return False
    if parsed.port is not None or parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    raw_path = parsed.path or ""
    decoded_path = unquote(raw_path)
    if not raw_path.startswith("/Archives/edgar/data/") or not decoded_path.startswith("/Archives/edgar/data/"):
        return False
    for p in (raw_path, decoded_path):
        if ".." in p or "\\" in p or "\x00" in p:
            return False
    return True


class _SecTextExtractor(HTMLParser):
    """Linear-time HTML-to-text extractor that drops `<script>` and `<style>` blocks without regex backtracking."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)


def strip_sec_html(raw_html: str, *, max_chars: int = 800) -> str:
    """Extract clean plain-text summary excerpt from SEC 8-K HTML/text with no HTML or control chars."""
    if not raw_html:
        return ""
    parser = _SecTextExtractor()
    parser.feed(raw_html[:250_000])
    parser.close()
    return _sanitize_text(" ".join(parser._chunks), max_chars=max_chars)


class CatalystIntelStore:
    """Persistent local SQLite store for news, 8-K summaries, EPS revision history, and 13D/13G stakes."""

    def __init__(self, db_path: Path = DEFAULT_CATALYST_DB_PATH) -> None:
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
                CREATE TABLE IF NOT EXISTS company_news_cache (
                    ticker TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, as_of)
                );

                CREATE TABLE IF NOT EXISTS sec_8k_summary_cache (
                    accession TEXT PRIMARY KEY,
                    cik INTEGER NOT NULL,
                    ticker TEXT NOT NULL,
                    filing_date TEXT,
                    items_json TEXT NOT NULL,
                    catalyst_tags_json TEXT NOT NULL,
                    excerpt TEXT NOT NULL,
                    filing_url TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS eps_revision_history (
                    ticker TEXT NOT NULL,
                    obs_date TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    period TEXT,
                    current_eps REAL,
                    ago_30d_eps REAL,
                    change_pct REAL,
                    detail_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, obs_date)
                );

                CREATE INDEX IF NOT EXISTS idx_eps_rev_ticker_date
                    ON eps_revision_history (ticker, obs_date);

                CREATE TABLE IF NOT EXISTS sec_activist_stakes (
                    cik INTEGER NOT NULL,
                    accession TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    form_type TEXT NOT NULL,
                    filing_date TEXT NOT NULL,
                    filing_url TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (cik, accession)
                );

                CREATE INDEX IF NOT EXISTS idx_activist_ticker_date
                    ON sec_activist_stakes (ticker, filing_date);
                """
            )
            conn.commit()

    # --- 1. Cached Company News ----------------------------------------------------------------

    def get_cached_news(self, ticker: str, as_of: dt.date) -> list[dict[str, Any]] | None:
        sym = ticker.upper().strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM company_news_cache WHERE ticker = ? AND as_of = ?",
                (sym, as_of.isoformat()),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            return None

    def put_cached_news(self, ticker: str, as_of: dt.date, items: list[dict[str, Any]]) -> None:
        sym = ticker.upper().strip()
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO company_news_cache (ticker, as_of, payload_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ticker, as_of) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at
                """,
                (sym, as_of.isoformat(), json.dumps(items), now),
            )
            conn.commit()

    # --- 2. Permanent SEC 8-K Excerpt & Tag Cache ---------------------------------------------

    def get_8k_summary(self, accession: str) -> dict[str, Any] | None:
        acc = accession.strip()
        if not acc:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT accession, cik, ticker, filing_date, items_json, catalyst_tags_json, excerpt, filing_url
                FROM sec_8k_summary_cache WHERE accession = ?
                """,
                (acc,),
            ).fetchone()
        if not row:
            return None
        return {
            "accession": row[0],
            "cik": row[1],
            "ticker": row[2],
            "filing_date": row[3],
            "items": json.loads(row[4]),
            "catalyst_tags": json.loads(row[5]),
            "excerpt": row[6],
            "filing_url": row[7],
            "cached": True,
        }

    def put_8k_summary(
        self,
        accession: str,
        *,
        cik: int,
        ticker: str,
        filing_date: str | None,
        items: list[str],
        catalyst_tags: list[str],
        excerpt: str,
        filing_url: str,
    ) -> None:
        acc = accession.strip()
        if not acc:
            return
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sec_8k_summary_cache (
                    accession, cik, ticker, filing_date, items_json,
                    catalyst_tags_json, excerpt, filing_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(accession) DO UPDATE SET
                    items_json = excluded.items_json,
                    catalyst_tags_json = excluded.catalyst_tags_json,
                    excerpt = excluded.excerpt,
                    updated_at = excluded.updated_at
                """,
                (
                    acc,
                    int(cik),
                    ticker.upper().strip(),
                    filing_date,
                    json.dumps(items),
                    json.dumps(catalyst_tags),
                    excerpt,
                    filing_url,
                    now,
                ),
            )
            conn.commit()

    # --- 3. EPS Revision History & Velocity (3-Day TTL) ---------------------------------------

    def get_fresh_eps_revision(
        self,
        ticker: str,
        as_of: dt.date,
        *,
        max_age_days: int = 3,
    ) -> dict[str, Any] | None:
        sym = ticker.upper().strip()
        cutoff = (as_of - dt.timedelta(days=int(max_age_days))).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT obs_date, direction, detail_json
                FROM eps_revision_history
                WHERE ticker = ? AND obs_date >= ? AND obs_date <= ?
                ORDER BY obs_date DESC
                LIMIT 1
                """,
                (sym, cutoff, as_of.isoformat()),
            ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row[2])
            if isinstance(payload, dict):
                payload["eps_revision_cached_date"] = row[0]
                return payload
        except json.JSONDecodeError:
            return None
        return None

    def record_eps_revision(self, ticker: str, as_of: dt.date, rev: dict[str, Any]) -> None:
        sym = ticker.upper().strip()
        if not sym or not rev:
            return
        direction = str(rev.get("eps_revision_direction") or "UNKNOWN").upper()
        detail = rev.get("eps_revision_detail")
        period = detail.get("period") if isinstance(detail, dict) else None
        cur_eps = _opt_float(detail.get("current")) if isinstance(detail, dict) else None
        ago_eps = _opt_float(detail.get("30_days_ago")) if isinstance(detail, dict) else None
        chg_pct = _opt_float(detail.get("change_pct")) if isinstance(detail, dict) else None
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO eps_revision_history (
                    ticker, obs_date, direction, period, current_eps,
                    ago_30d_eps, change_pct, detail_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, obs_date) DO UPDATE SET
                    direction = excluded.direction,
                    period = excluded.period,
                    current_eps = excluded.current_eps,
                    ago_30d_eps = excluded.ago_30d_eps,
                    change_pct = excluded.change_pct,
                    detail_json = excluded.detail_json,
                    updated_at = excluded.updated_at
                """,
                (sym, as_of.isoformat(), direction, period, cur_eps, ago_eps, chg_pct, json.dumps(rev), now),
            )
            conn.commit()

    def compute_eps_revision_velocity(self, ticker: str, as_of: dt.date) -> dict[str, Any]:
        """Compare newest EPS revision change% against earlier observations to classify acceleration/reversal."""
        sym = ticker.upper().strip()
        cutoff = (as_of - dt.timedelta(days=60)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT obs_date, direction, change_pct
                FROM eps_revision_history
                WHERE ticker = ? AND obs_date >= ? AND obs_date <= ? AND change_pct IS NOT NULL
                ORDER BY obs_date ASC
                """,
                (sym, cutoff, as_of.isoformat()),
            ).fetchall()
        if len(rows) < 2:
            return {"observations": len(rows), "velocity": "INSUFFICIENT_HISTORY", "delta_change_pct": None}
        first_chg = float(rows[0][2])
        last_chg = float(rows[-1][2])
        delta = round(last_chg - first_chg, 2)
        if first_chg <= 0 < last_chg:
            vel = "REVERSING_UP"
        elif first_chg >= 0 > last_chg:
            vel = "REVERSING_DOWN"
        elif last_chg > 0 and delta >= 1.0:
            vel = "ACCELERATING_UP"
        elif last_chg < 0 and delta <= -1.0:
            vel = "ACCELERATING_DOWN"
        else:
            vel = "STEADY"
        return {
            "observations": len(rows),
            "first_date": rows[0][0],
            "latest_date": rows[-1][0],
            "delta_change_pct": delta,
            "velocity": vel,
        }

    # --- 4. Permanent SEC 13D / 13G Activist & Large-Stake Cache -------------------------------

    def upsert_activist_stakes(self, cik: int, ticker: str, stakes: list[dict[str, Any]]) -> int:
        sym = ticker.upper().strip()
        if not stakes:
            return 0
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        written = 0
        with self._connect() as conn:
            for st in stakes:
                acc = str(st.get("accession") or "").strip()
                form_type = str(st.get("form_type") or "").strip().upper()
                fdate = str(st.get("filing_date") or "").strip()[:10]
                furl = str(st.get("filing_url") or "").strip()
                if not acc or not form_type or len(fdate) != 10:
                    continue
                conn.execute(
                    """
                    INSERT INTO sec_activist_stakes (
                        cik, accession, ticker, form_type, filing_date, filing_url, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cik, accession) DO UPDATE SET
                        ticker = excluded.ticker,
                        form_type = excluded.form_type,
                        filing_date = excluded.filing_date,
                        filing_url = excluded.filing_url,
                        updated_at = excluded.updated_at
                    """,
                    (int(cik), acc, sym, form_type, fdate, furl, now),
                )
                written += 1
            conn.commit()
        return written

    def get_recent_activist_stakes(
        self,
        ticker: str,
        as_of: dt.date,
        *,
        lookback_days: int = 180,
    ) -> list[dict[str, Any]]:
        sym = ticker.upper().strip()
        cutoff = (as_of - dt.timedelta(days=int(lookback_days))).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT accession, form_type, filing_date, filing_url
                FROM sec_activist_stakes
                WHERE ticker = ? AND filing_date >= ? AND filing_date <= ?
                ORDER BY filing_date DESC
                """,
                (sym, cutoff, as_of.isoformat()),
            ).fetchall()
        return [
            {
                "accession": r[0],
                "form_type": r[1],
                "filing_date": r[2],
                "filing_url": r[3],
                "is_activist_13d": r[1] in ACTIVIST_FORMS,
            }
            for r in rows
        ]


# --- Public Orchestration Helpers --------------------------------------------------------------


def get_or_fetch_company_news(
    ticker: str,
    as_of: dt.date,
    store: CatalystIntelStore,
    *,
    fetcher: Callable[[str, dt.date], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Return cached tagged news for `(ticker, as_of)`, calling `fetcher` only on a cache miss."""
    cached = store.get_cached_news(ticker, as_of)
    if cached is not None:
        return cached
    raw_items = fetcher(ticker, as_of) or []
    enriched: list[dict[str, Any]] = []
    for item in raw_items:
        headline = _sanitize_text(str(item.get("headline") or ""), max_chars=240)
        summary = _sanitize_text(str(item.get("summary") or ""), max_chars=400)
        safe_url = _sanitize_http_url(item.get("url"))
        tags = classify_catalyst_tags(f"{headline} {summary}")
        cleaned_item = {**item, "headline": headline, "summary": summary, "catalyst_tags": tags}
        if "url" in item:
            cleaned_item["url"] = safe_url
        enriched.append(cleaned_item)
    store.put_cached_news(ticker, as_of, enriched)
    return enriched


def fetch_or_cache_8k_summary(
    sec_client: Any,
    store: CatalystIntelStore,
    *,
    cik: int,
    ticker: str,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Fetch & permanently cache a clean plain-text excerpt + catalyst tags for an SEC 8-K event."""
    url = str(event.get("filing_url") or "").strip()
    if not is_allowed_sec_doc_url(url):
        return None
    acc = str(event.get("accession") or "").strip()
    if not acc:
        parts = urlparse(url).path.strip("/").split("/")
        acc = parts[-2] if len(parts) >= 2 else ""
    if not acc:
        return None

    cached = store.get_8k_summary(acc)
    if cached is not None:
        return cached
    try:
        resp = sec_client._get(url)
        excerpt = strip_sec_html(getattr(resp, "text", "") or "", max_chars=800)
    except Exception:
        return None
    tags = classify_catalyst_tags(excerpt)
    items = list(event.get("items") or [])
    fdate = str(event.get("date") or "")[:10] or None
    store.put_8k_summary(
        acc,
        cik=cik,
        ticker=ticker,
        filing_date=fdate,
        items=items,
        catalyst_tags=tags,
        excerpt=excerpt,
        filing_url=url,
    )
    return {
        "accession": acc,
        "cik": int(cik),
        "ticker": ticker.upper().strip(),
        "filing_date": fdate,
        "items": items,
        "catalyst_tags": tags,
        "excerpt": excerpt,
        "filing_url": url,
        "cached": False,
    }


def get_or_fetch_eps_revision(
    ticker: str,
    as_of: dt.date,
    store: CatalystIntelStore,
    *,
    fetcher: Callable[[str], dict[str, Any]],
    max_age_days: int = 3,
) -> dict[str, Any]:
    """Return fresh cached EPS revision (3-day TTL) or fetch live, record history, and attach velocity."""
    rev = store.get_fresh_eps_revision(ticker, as_of, max_age_days=max_age_days)
    if rev is None:
        rev = dict(fetcher(ticker) or {})
        if rev.get("eps_revision_known"):
            store.record_eps_revision(ticker, as_of, rev)
    out = dict(rev)
    out["eps_revision_velocity"] = store.compute_eps_revision_velocity(ticker, as_of)
    return out


def extract_and_cache_activist_stakes(
    cik: int,
    ticker: str,
    submissions: dict[str, Any],
    as_of: dt.date,
    store: CatalystIntelStore,
    *,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """Extract SC 13D/13G filings from already-fetched SEC `submissions` JSON, cache forever, and summarize."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []

    extracted: list[dict[str, Any]] = []
    for idx, form in enumerate(forms):
        f = str(form).upper().strip()
        if f not in ALL_STAKE_FORMS:
            continue
        fdate = str(dates[idx])[:10] if idx < len(dates) else ""
        acc = str(accessions[idx]).strip() if idx < len(accessions) else ""
        pdoc = str(docs[idx]).strip() if idx < len(docs) else ""
        if len(fdate) != 10 or not acc:
            continue
        acc_nodash = acc.replace("-", "")
        furl = (
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{pdoc}"
            if pdoc
            else f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/"
        )
        extracted.append(
            {
                "accession": acc,
                "form_type": f,
                "filing_date": fdate,
                "filing_url": furl,
            }
        )
    if extracted:
        store.upsert_activist_stakes(cik, ticker, extracted)
    return summarize_activist_stakes(ticker, as_of, store, lookback_days=lookback_days)


def summarize_activist_stakes(
    ticker: str,
    as_of: dt.date,
    store: CatalystIntelStore,
    *,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """Summarize stored 13D/13G stakes within `lookback_days`."""
    rows = store.get_recent_activist_stakes(ticker, as_of, lookback_days=lookback_days)
    activist_13d = [r for r in rows if r["is_activist_13d"]]
    passive_13g = [r for r in rows if not r["is_activist_13d"]]
    cutoff_90 = (as_of - dt.timedelta(days=90)).isoformat()
    fresh_13d = [r for r in activist_13d if r["filing_date"] >= cutoff_90]
    return {
        "has_fresh_activist_13d": bool(fresh_13d),
        "activist_13d_count_180d": len(activist_13d),
        "passive_13g_count_180d": len(passive_13g),
        "latest_activist_13d_date": activist_13d[0]["filing_date"] if activist_13d else None,
        "recent_filings": rows[:5],
    }


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if f != f else f
    except (TypeError, ValueError):
        return None
