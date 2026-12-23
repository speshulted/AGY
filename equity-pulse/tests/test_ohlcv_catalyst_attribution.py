"""Unit tests for Phase 2 & 3 modules: OhlcvBarStore, CatalystIntelStore, and Factor Attribution."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

import pandas as pd

from src.attribution import build_factor_attribution, format_attribution_markdown
from src.ingest.catalyst_intel import (
    CatalystIntelStore,
    classify_catalyst_tags,
    extract_and_cache_activist_stakes,
    fetch_or_cache_8k_summary,
    get_or_fetch_company_news,
    get_or_fetch_eps_revision,
    is_allowed_sec_doc_url,
    strip_sec_html,
)
from src.ingest.ohlcv_store import (
    OhlcvBarStore,
    compute_earnings_move_stats,
    fetch_incremental_ohlcv_snapshots,
)


def _make_bars_df(
    start: dt.date,
    n_days: int,
    *,
    base_price: float = 100.0,
    step: float = 0.25,
    scale: float = 1.0,
) -> pd.DataFrame:
    dates = pd.bdate_range(start=start, periods=n_days)
    rows = []
    for i, d in enumerate(dates):
        c = round((base_price + i * step) * scale, 4)
        rows.append({"Open": c * 0.995, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1_500_000.0})
    return pd.DataFrame(rows, index=dates)


def test_incremental_ohlcv_warm_delta_and_split_refresh(tmp_path: Path) -> None:
    store = OhlcvBarStore(tmp_path / "ohlcv_bars.db")
    calls: list[tuple[list[str], str]] = []

    full_aapl = _make_bars_df(dt.date(2026, 2, 1), 200, base_price=150.0)
    full_split = _make_bars_df(dt.date(2026, 2, 1), 200, base_price=200.0)

    def _cold_dl(tickers: list[str], period: str) -> dict[str, pd.DataFrame]:
        calls.append((list(tickers), period))
        out = {}
        if "AAPL" in tickers:
            out["AAPL"] = full_aapl
        if "NVDA" in tickers:
            out["NVDA"] = full_split
        return out

    # Cold run: both tickers download 1y
    as_of = full_aapl.index[-1].date()
    snaps1, stats1 = fetch_incremental_ohlcv_snapshots(
        ["AAPL", "NVDA"],
        store,
        as_of=as_of,
        now=dt.datetime(2026, 12, 22, 22, 0, tzinfo=dt.timezone.utc),
        downloader=_cold_dl,
    )
    assert stats1["cold_full_count"] == 2
    assert stats1["warm_delta_count"] == 0
    assert set(snaps1.keys()) == {"AAPL", "NVDA"}

    # Warm run next trading day: AAPL matches stored closes (5d delta only);
    # NVDA has a 2-for-1 split (closes halved) -> automatic 1y replacement!
    next_day = as_of + dt.timedelta(days=1)
    aapl_delta = pd.concat(
        [
            full_aapl.tail(3),
            pd.DataFrame(
                [{"Open": 201.0, "High": 203.0, "Low": 200.0, "Close": 202.0, "Volume": 1_800_000.0}],
                index=pd.DatetimeIndex([pd.Timestamp(next_day)]),
            ),
        ]
    )
    nvda_split_full = _make_bars_df(dt.date(2026, 2, 1), 200, base_price=200.0, scale=0.5)
    nvda_split_delta = nvda_split_full.tail(4)

    calls.clear()

    def _warm_dl(tickers: list[str], period: str) -> dict[str, pd.DataFrame]:
        calls.append((list(tickers), period))
        out = {}
        if period == "5d":
            if "AAPL" in tickers:
                out["AAPL"] = aapl_delta
            if "NVDA" in tickers:
                out["NVDA"] = nvda_split_delta
        else:
            if "NVDA" in tickers:
                out["NVDA"] = nvda_split_full
        return out

    snaps2, stats2 = fetch_incremental_ohlcv_snapshots(
        ["AAPL", "NVDA"],
        store,
        as_of=next_day,
        now=dt.datetime(2026, 12, 22, 22, 0, tzinfo=dt.timezone.utc),
        downloader=_warm_dl,
    )
    assert stats2["warm_delta_count"] == 2
    assert stats2["cold_full_count"] == 0
    assert stats2["split_refresh_count"] == 1
    assert any(p == "5d" for _, p in calls)
    assert any(t == ["NVDA"] and p == "1y" for t, p in calls)
    assert snaps2["AAPL"].close == 202.0
    assert abs(snaps2["NVDA"].close - float(nvda_split_full["Close"].iloc[-1])) < 0.01


def test_compute_earnings_move_stats_local_bars(tmp_path: Path) -> None:
    store = OhlcvBarStore(tmp_path / "ohlcv_bars.db")
    dates = pd.bdate_range(start="2026-07-01", periods=30)
    closes = [100.0] * 30
    # Event 1: 2026-07-10 AMC -> reaction bar is next trading day (index 8), +10%
    closes[8] = 110.0
    for i in range(9, 30):
        closes[i] = 110.0
    # Event 2: 2026-07-24 BMO -> reaction bar is same day (index 17), -5%
    closes[17] = 104.5
    for i in range(18, 30):
        closes[i] = 104.5

    df = pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": [1_000_000.0] * 30},
        index=dates,
    )
    store.upsert_bars("TEST", df)

    earnings_rows = [
        {"report_date": dates[7].strftime("%Y-%m-%d"), "report_hour": "amc"},
        {"report_date": dates[17].strftime("%Y-%m-%d"), "report_hour": "bmo"},
    ]
    stats = compute_earnings_move_stats(store, "TEST", earnings_rows)
    assert stats["events_measured"] == 2
    assert stats["avg_abs_move_pct"] == 7.5
    assert stats["max_abs_move_pct"] == 10.0
    assert stats["last_move_pct"] == -5.0
    assert stats["up_count"] == 1
    assert stats["down_count"] == 1
    assert "avg abs move 7.5%" in stats["summary"]


def test_catalyst_news_cache_and_tags(tmp_path: Path) -> None:
    store = CatalystIntelStore(tmp_path / "catalyst_intel.db")
    calls = {"n": 0}

    def _fetch(sym: str, as_of: dt.date) -> list[dict[str, Any]]:
        calls["n"] += 1
        return [
            {"headline": "Acme raises guidance after multi-year DoD contract award", "summary": "Strong Q3"},
            {"headline": "Acme announces secondary offering of common stock", "summary": "Dilution risk"},
        ]

    today = dt.date(2026, 12, 22)
    first = get_or_fetch_company_news("ACME", today, store, fetcher=_fetch)
    second = get_or_fetch_company_news("ACME", today, store, fetcher=_fetch)
    assert calls["n"] == 1
    assert first == second
    assert "GUIDANCE_RAISE" in first[0]["catalyst_tags"]
    assert "CONTRACT_WIN" in first[0]["catalyst_tags"]
    assert "OFFERING_DILUTION" in first[1]["catalyst_tags"]


def test_sec_8k_ssrf_guard_and_permanent_cache(tmp_path: Path) -> None:
    # Strict SSRF allowlist checks
    assert is_allowed_sec_doc_url("https://www.sec.gov/Archives/edgar/data/1334933/000143774926039288/uec8k.htm")
    assert not is_allowed_sec_doc_url("http://www.sec.gov/Archives/edgar/data/1334933/0001/a.htm")
    assert not is_allowed_sec_doc_url("https://169.254.169.254/latest/meta-data/")
    assert not is_allowed_sec_doc_url("https://evil.example.com/Archives/edgar/data/1/2/a.htm")
    assert not is_allowed_sec_doc_url("https://www.sec.gov/Archives/edgar/data/1/../secret")
    assert not is_allowed_sec_doc_url("https://user@www.sec.gov/Archives/edgar/data/1/2/a.htm")

    store = CatalystIntelStore(tmp_path / "catalyst_intel.db")
    calls = {"get": 0}

    class _FakeResp:
        text = "<html><style>.x{color:red}</style><body><p>Company announces FDA approval and share repurchase.</p></body></html>"

    class _FakeSec:
        def _get(self, url: str) -> _FakeResp:
            calls["get"] += 1
            return _FakeResp()

    sec = _FakeSec()
    event = {
        "date": "2026-12-20",
        "items": ["8.01"],
        "filing_url": "https://www.sec.gov/Archives/edgar/data/1234/000123426000010/doc.htm",
    }
    first = fetch_or_cache_8k_summary(sec, store, cik=1234, ticker="BIOT", event=event)
    assert first is not None and first["cached"] is False
    assert "FDA_REGULATORY" in first["catalyst_tags"]
    assert "BUYBACK_DIVIDEND" in first["catalyst_tags"]
    assert calls["get"] == 1

    # Second call hits permanent cache (zero HTTP calls)
    second = fetch_or_cache_8k_summary(sec, store, cik=1234, ticker="BIOT", event=event)
    assert second is not None and second["cached"] is True
    assert calls["get"] == 1

    # Blocked URL returns None without calling _get
    bad = fetch_or_cache_8k_summary(
        sec,
        store,
        cik=1234,
        ticker="BIOT",
        event={"date": "2026-12-20", "items": ["8.01"], "filing_url": "http://127.0.0.1:8080/admin"},
    )
    assert bad is None
    assert calls["get"] == 1
    assert strip_sec_html("<script>alert(1)</script><div>Hello &amp; world</div>") == "Hello & world"
    assert "<script>" not in strip_sec_html("&lt;script&gt;alert(1)&lt;/script&gt;Safe text")
    assert not is_allowed_sec_doc_url("https://www.sec.gov/Archives/edgar/data/1/%2e%2e/secret")
    assert not is_allowed_sec_doc_url("https://www.sec.gov/Archives/edgar/data/1/2/a.htm?foo=bar")
    assert not is_allowed_sec_doc_url("https://www.sec.gov/Archives/edgar/data/1/2/a.htm#frag")
    assert classify_catalyst_tags("CEO resigns amid SEC investigation") == ["LITIGATION_INVESTIGATION", "EXEC_CHANGE"]


def test_security_sanitization_news_urls_and_api_key_redaction(tmp_path: Path, monkeypatch: Any) -> None:
    import pytest
    import requests
    from src.ingest import macro_earnings

    store = CatalystIntelStore(tmp_path / "catalyst_intel.db")
    items = get_or_fetch_company_news(
        "SAFE",
        dt.date(2026, 12, 22),
        store,
        fetcher=lambda _s, _d: [
            {"headline": "Normal\x00\nHeadline <img src=x>", "summary": "Ok\x07", "url": "javascript:alert(1)"},
            {"headline": "Valid news", "summary": "Clean", "url": "https://example.com/article"},
        ],
    )
    assert items[0]["url"] == ""
    assert "\x00" not in items[0]["headline"] and "<" not in items[0]["headline"]
    assert items[1]["url"] == "https://example.com/article"

    def _boom_get(url: str, **kwargs: Any) -> Any:
        raise requests.ConnectionError(f"failed {url}?api_key=SUPER_SECRET_KEY_123")

    monkeypatch.setattr(macro_earnings, "_http_get", _boom_get)
    with pytest.raises(requests.RequestException) as fred_exc:
        macro_earnings._fetch_fred_latest("DGS10", "SUPER_SECRET_KEY_123")
    assert "SUPER_SECRET_KEY_123" not in str(fred_exc.value)

    with pytest.raises(requests.RequestException) as fh_exc:
        macro_earnings._finnhub("/company-news", "SUPER_SECRET_KEY_123")
    assert "SUPER_SECRET_KEY_123" not in str(fh_exc.value)


def test_eps_revision_cache_ttl_and_velocity(tmp_path: Path) -> None:
    store = CatalystIntelStore(tmp_path / "catalyst_intel.db")
    calls = {"n": 0}

    def _fetch_v1(_sym: str) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "eps_revision_direction": "UP",
            "eps_revision_known": True,
            "eps_revision_detail": {"period": "0q", "current": 1.05, "30_days_ago": 1.00, "change_pct": 5.0},
        }

    d1 = dt.date(2026, 12, 10)
    r1 = get_or_fetch_eps_revision("PLTR", d1, store, fetcher=_fetch_v1, max_age_days=3)
    assert calls["n"] == 1
    assert r1["eps_revision_velocity"]["velocity"] == "INSUFFICIENT_HISTORY"

    # Within 3-day TTL -> served from cache without calling fetcher
    r2 = get_or_fetch_eps_revision("PLTR", d1 + dt.timedelta(days=2), store, fetcher=_fetch_v1, max_age_days=3)
    assert calls["n"] == 1
    assert r2["eps_revision_cached_date"] == "2026-12-10"

    # Past TTL with higher upward revision -> ACCELERATING_UP
    def _fetch_v2(_sym: str) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "eps_revision_direction": "UP",
            "eps_revision_known": True,
            "eps_revision_detail": {"period": "0q", "current": 1.12, "30_days_ago": 1.00, "change_pct": 12.0},
        }

    r3 = get_or_fetch_eps_revision("PLTR", d1 + dt.timedelta(days=10), store, fetcher=_fetch_v2, max_age_days=3)
    assert calls["n"] == 2
    assert r3["eps_revision_velocity"]["velocity"] == "ACCELERATING_UP"
    assert r3["eps_revision_velocity"]["delta_change_pct"] == 7.0


def test_activist_13d_13g_extraction_and_cache(tmp_path: Path) -> None:
    store = CatalystIntelStore(tmp_path / "catalyst_intel.db")
    submissions = {
        "filings": {
            "recent": {
                "form": ["10-Q", "SC 13D", "SC 13G/A", "SC 13D/A"],
                "filingDate": ["2026-11-15", "2026-11-20", "2026-10-01", "2025-01-10"],
                "accessionNumber": ["0001-26-01", "0001-26-02", "0001-26-03", "0001-25-04"],
                "primaryDocument": ["q3.htm", "d13.htm", "g13.htm", "old13d.htm"],
            }
        }
    }
    summary = extract_and_cache_activist_stakes(
        9999,
        "ACME",
        submissions,
        dt.date(2026, 12, 22),
        store,
        lookback_days=180,
    )
    assert summary["has_fresh_activist_13d"] is True
    assert summary["activist_13d_count_180d"] == 1
    assert summary["passive_13g_count_180d"] == 1
    assert summary["latest_activist_13d_date"] == "2026-11-20"

    # End-to-end regression test through SecEdgarClient.fetch_ticker_sec_profile with catalyst_store
    from src.ingest.sec_edgar import SecEdgarClient

    sec = SecEdgarClient(user_agent="Test test@example.org", catalyst_store=store)
    sec._cik_map = {"ACME": 9999}
    sec.fetch_submissions = lambda _cik: submissions  # type: ignore[method-assign]
    sec.fetch_companyfacts = lambda _cik: {}  # type: ignore[method-assign]
    prof = sec.fetch_ticker_sec_profile("ACME", dt.date(2026, 12, 22))
    assert prof["activist_stakes"]["has_fresh_activist_13d"] is True


def test_factor_attribution_buckets_regimes_and_tags(tmp_path: Path) -> None:
    db = tmp_path / "signal_ledger.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            ticker TEXT NOT NULL,
            bucket INTEGER NOT NULL,
            direction TEXT NOT NULL
        );
        CREATE TABLE signal_grades (
            signal_id INTEGER PRIMARY KEY,
            verdict TEXT NOT NULL,
            excess_after_cost REAL,
            market_rel_after_cost REAL
        );
        """
    )
    rows = [
        ("2026-12-01", "AAA", 2, "LONG", "WIN", 0.08, 0.06),
        ("2026-12-01", "BBB", 2, "LONG", "WIN", 0.04, 0.03),
        ("2026-12-02", "CCC", 1, "SHORT", "LOSS", -0.05, -0.04),
        ("2026-12-02", "DDD", 3, "LONG", "PENDING", None, None),
        ("2026-12-02", "EEE", 1, "LONG", "VOID", 0.12, 0.10),
    ]
    for rd, sym, b, d, v, ex, rel in rows:
        cur = conn.execute("INSERT INTO signals (run_date, ticker, bucket, direction) VALUES (?, ?, ?, ?)", (rd, sym, b, d))
        conn.execute(
            "INSERT INTO signal_grades (signal_id, verdict, excess_after_cost, market_rel_after_cost) VALUES (?, ?, ?, ?)",
            (cur.lastrowid, v, ex, rel),
        )
    conn.commit()
    conn.close()

    # Candidate files supplying regime + factor tags
    (tmp_path / "candidates_2026-12-01.json").write_text(
        json.dumps(
            {
                "macro": {"choppy_regime": False},
                "buckets": {
                    "bucket_2": [
                        {
                            "ticker": "AAA",
                            "sec": {"insider_summary": {"open_market_buys": 2}},
                            "earnings": {"is_pead": True, "beat_streak": 4, "eps_revision_direction": "UP"},
                            "ats_footprint": {"ats_accumulation_spike": True},
                            "options_flow": {"gex": {"call_wall": 50.0}},
                        },
                        {"ticker": "BBB", "earnings": {"beat_streak": 3}},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "candidates_2026-12-02.json").write_text(
        json.dumps({"macro": {"choppy_regime": True}, "buckets": {"bucket_1": [{"ticker": "CCC"}]}}),
        encoding="utf-8",
    )

    report = build_factor_attribution(db, tmp_path, min_samples=1)
    assert report["total_closed"] == 3  # PENDING and VOID excluded
    assert report["overall"]["wins"] == 2
    assert report["overall"]["losses"] == 1
    assert report["by_regime"]["CALM"]["win_rate_pct"] == 100.0
    assert report["by_regime"]["CHOPPY"]["win_rate_pct"] == 0.0
    assert report["by_signal_tag"]["insider_buy"]["mean_excess_pct"] == 8.0
    assert report["by_signal_tag"]["beat_streak_3plus"]["count"] == 2
    assert report["by_signal_tag"]["ats_spike"]["count"] == 1

    md = format_attribution_markdown(report)
    assert "Factor Attribution Scorecard" in md
    assert "Bucket 2 (Swings)" in md
    assert "insider_buy" in md
