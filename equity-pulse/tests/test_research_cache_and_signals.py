"""Tests for Step 2: persistent ResearchCache, disk caches, expanded FRED macro, calendar, news, and market breadth."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.enrich import enrich_candidates
from src.ingest import finra_short, lazy_prices, macro_earnings
from src.ingest.market_data import MarketSnapshot, compute_market_breadth, enrich_snapshot_metadata
from src.ingest.research_cache import ResearchCache
from src.ingest.sec_edgar import SecEdgarClient


def _make_snap(
    ticker: str,
    *,
    close: float = 100.0,
    prev_close: float = 98.0,
    sma50: float | None = 95.0,
    sma200: float | None = 90.0,
    high_52w: float | None = 102.0,
    low_52w: float | None = 70.0,
) -> MarketSnapshot:
    return MarketSnapshot(
        ticker=ticker,
        as_of="2026-12-22",
        close=close,
        prev_close=prev_close,
        gap_pct=0.0,
        sma20=close,
        ema20=close,
        sma50=sma50,
        sma200=sma200,
        high_20d=close,
        low_20d=close * 0.95,
        high_55d=close,
        low_50d=close * 0.9,
        high_52w=high_52w,
        low_52w=low_52w,
        atr14=2.0,
        atr_extension=0.5,
        avg_vol_20d=1_000_000.0,
        rvol_20d=1.2,
        avg_dollar_vol_20d=100_000_000.0,
    )


def test_research_cache_earnings_persistence_and_beat_streak(tmp_path: Path) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    rc.upsert_earnings(
        "AAPL",
        [
            {"period_date": "2026-09-30", "eps_actual": 2.10, "eps_estimate": 1.98, "source": "finnhub"},
            {"period_date": "2026-06-30", "eps_actual": 2.02, "eps_estimate": 1.89, "source": "finnhub"},
            {"period_date": "2026-03-31", "eps_actual": 2.01, "eps_estimate": 1.94, "source": "finnhub"},
            {"period_date": "2025-12-31", "eps_actual": 2.50, "eps_estimate": 2.60, "source": "finnhub"},
            {"period_date": "2027-01-27", "report_date": "2027-01-27", "report_hour": "amc", "source": "finnhub"},
        ],
    )
    # Upserting a partial row must not erase existing non-null EPS figures
    rc.upsert_earnings("AAPL", [{"period_date": "2026-09-30", "report_date": "2026-10-29", "source": "sec_8k_2.02"}])

    summary = rc.summarize_earnings_persistence("AAPL", dt.date(2026, 12, 22))
    assert summary["quarters_tracked"] == 4
    assert summary["beat_streak"] == 3
    assert summary["beats_in_last_4"] == 3
    assert summary["last_earnings_date"] == "2026-10-29"
    assert summary["last_eps_actual"] == 2.10
    assert summary["next_earnings_date"] == "2027-01-27"
    assert summary["days_to_earnings"] == 36
    assert summary["avg_surprise_pct_4q"] is not None


def test_ticker_metadata_cache_hits_and_expires(tmp_path: Path) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    today = dt.date(2026, 12, 22)
    rc.upsert_metadata(
        "PLTR",
        {
            "sector": "Technology",
            "industry": "Software - Infrastructure",
            "exchange": "NMS",
            "quote_type": "EQUITY",
            "float_shares": 2_000_000_000.0,
            "shares_outstanding": 2_200_000_000.0,
            "market_cap": 150_000_000_000.0,
            "enterprise_value": 146_000_000_000.0,
        },
        today=today,
    )
    snap = _make_snap("PLTR", close=80.0)
    # Should populate purely from cache without invoking yfinance
    enrich_snapshot_metadata(snap, yf_session=None, research_cache=rc, as_of=today + dt.timedelta(days=5))
    assert snap.sector == "Technology"
    assert snap.industry == "Software - Infrastructure"
    assert snap.float_shares == 2_000_000_000.0
    assert snap.market_cap == round(2_200_000_000.0 * 80.0, 2)

    # Expired after > 14 days
    assert rc.get_fresh_metadata("PLTR", max_age_days=14, today=today + dt.timedelta(days=15)) is None


def test_iv_history_and_macro_percentile(tmp_path: Path) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    base = dt.date(2026, 12, 1)
    for i, iv in enumerate((0.20, 0.30, 0.40, 0.50)):
        rc.record_iv("RBRK", base + dt.timedelta(days=i), iv, source="schwab")
    # Below min_observations=5 -> rank/percentile remain None
    low_obs = rc.compute_iv_rank("RBRK", 0.50, base + dt.timedelta(days=4))
    assert low_obs["iv_observations"] == 4
    assert low_obs["iv_rank_pct"] is None

    rc.record_iv("RBRK", base + dt.timedelta(days=4), 0.60, source="schwab")
    stats = rc.compute_iv_rank("RBRK", 0.50, base + dt.timedelta(days=4))
    assert stats["iv_observations"] == 5
    assert stats["iv_rank_pct"] == 75.0
    assert stats["iv_percentile_pct"] == 80.0

    for i, hy in enumerate((3.0, 3.2, 3.5, 4.0, 4.8)):
        rc.record_macro("BAMLH0A0HYM2", base + dt.timedelta(days=i), hy)
    mp = rc.macro_percentile("BAMLH0A0HYM2", 4.8, base + dt.timedelta(days=4))
    assert mp["observations"] == 5
    assert mp["percentile_1y"] == 100.0


def test_lazy_prices_uses_research_cache(tmp_path: Path) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    calls = {"get": 0}

    class _FakeResp:
        def __init__(self, text: str) -> None:
            self.text = text

    class _FakeSec:
        def fetch_submissions(self, cik: int) -> dict[str, Any]:
            return {
                "filings": {
                    "recent": {
                        "form": ["10-Q", "10-Q"],
                        "filingDate": ["2026-11-05", "2025-11-06"],
                        "accessionNumber": ["0001-26-000001", "0001-25-000001"],
                        "primaryDocument": ["q3_26.htm", "q3_25.htm"],
                    }
                }
            }

        def _get(self, url: str) -> _FakeResp:
            calls["get"] += 1
            base_words = (
                "risk liquidity margin revenue guidance debt operating cashflow inventory customer "
                "supply backlog demand segment credit"
            )
            if "q3_26" in url:
                return _FakeResp(" ".join([base_words] * 4 + ["tariffs litigation impairment covenant"] * 6))
            return _FakeResp(" ".join([base_words] * 4 + ["expansion growth hiring innovation"] * 6))

    sec = _FakeSec()
    first = lazy_prices.fetch_lazy_prices_for_ticker(sec, "TEST", cik=1234, research_cache=rc)
    assert first["available"] is True
    assert calls["get"] == 2

    second = lazy_prices.fetch_lazy_prices_for_ticker(sec, "TEST", cik=1234, research_cache=rc)
    assert second["available"] is True
    assert second.get("cached") is True
    assert calls["get"] == 2  # Zero extra SEC document fetches!


def test_sec_client_caches_form4_companyfacts_and_frames(tmp_path: Path) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    frames_dir = tmp_path / "sec_frames"
    client = SecEdgarClient(
        user_agent="EquityPulseTest/1.0 (test@example.com)",
        frames_cache_dir=frames_dir,
        research_cache=rc,
    )
    client._cik_map = {"ACME": 12345}

    counts = {"form4": 0, "facts": 0, "frames": 0}
    sample_form4_xml = """
    <ownershipDocument>
      <reportingOwner>
        <reportingOwnerId><rptOwnerName>Jane Doe</rptOwnerName></reportingOwnerId>
        <reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
      </reportingOwner>
      <nonDerivativeTable>
        <nonDerivativeTransaction>
          <transactionDate><value>2026-12-20</value></transactionDate>
          <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
          <transactionAmounts>
            <transactionShares><value>1000</value></transactionShares>
            <transactionPricePerShare><value>50.0</value></transactionPricePerShare>
          </transactionAmounts>
        </nonDerivativeTransaction>
      </nonDerivativeTable>
    </ownershipDocument>
    """

    sample_sub = {
        "sic": "7372",
        "sicDescription": "Prepackaged Software",
        "filings": {
            "recent": {
                "form": ["4", "8-K", "10-Q"],
                "filingDate": ["2026-12-20", "2026-11-01", "2026-11-05"],
                "accessionNumber": ["0001-26-000111", "0001-26-000099", "0001-26-000100"],
                "primaryDocument": ["form4.xml", "earn8k.htm", "q3.htm"],
                "items": [[], ["2.02"], []],
            }
        },
    }
    sample_facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2025-10-01", "end": "2026-09-30", "val": 500_000_000, "form": "10-K"},
                        ]
                    }
                },
                "Assets": {"units": {"USD": [{"end": "2026-09-30", "val": 400_000_000, "form": "10-Q"}]}},
                "Liabilities": {"units": {"USD": [{"end": "2026-09-30", "val": 100_000_000, "form": "10-Q"}]}},
                "AssetsCurrent": {"units": {"USD": [{"end": "2026-09-30", "val": 200_000_000, "form": "10-Q"}]}},
                "LiabilitiesCurrent": {"units": {"USD": [{"end": "2026-09-30", "val": 50_000_000, "form": "10-Q"}]}},
                "RetainedEarningsAccumulatedDeficit": {
                    "units": {"USD": [{"end": "2026-09-30", "val": 120_000_000, "form": "10-Q"}]}
                },
                "OperatingIncomeLoss": {
                    "units": {"USD": [{"start": "2025-10-01", "end": "2026-09-30", "val": 80_000_000, "form": "10-K"}]}
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{"end": "2026-09-30", "val": 10_000_000, "form": "10-Q"}]}
                }
            },
        }
    }

    class _Resp:
        def __init__(self, text: str = "", data: Any = None) -> None:
            self.text = text
            self._data = data

        def json(self) -> Any:
            return self._data

    def _fake_get(url: str) -> _Resp:
        if "form4.xml" in url:
            counts["form4"] += 1
            return _Resp(text=sample_form4_xml)
        if "/frames/" in url:
            counts["frames"] += 1
            return _Resp(data={"data": [{"cik": 12345, "val": 100_000_000}]})
        raise AssertionError(f"Unexpected URL: {url}")

    client.fetch_submissions = lambda cik: sample_sub  # type: ignore[method-assign]
    def _fake_facts(cik: int) -> dict[str, Any]:
        counts["facts"] += 1
        return sample_facts
    client.fetch_companyfacts = _fake_facts  # type: ignore[method-assign]
    client._get = _fake_get  # type: ignore[method-assign]

    p1 = client.fetch_ticker_sec_profile("ACME", dt.date(2026, 12, 22), ref_price=50.0)
    assert counts["form4"] == 1
    assert counts["facts"] == 1
    assert p1["fundamentals"]["derived_market_cap"] == 500_000_000.0
    # 8-K 2.02 date persisted into earnings_history
    assert any(r["report_date"] == "2026-11-01" for r in rc.get_earnings_history("ACME"))

    # Second run at new price hits both Form 4 and companyfacts caches, and recomputes derived market cap
    p2 = client.fetch_ticker_sec_profile("ACME", dt.date(2026, 12, 22), ref_price=60.0)
    assert counts["form4"] == 1
    assert counts["facts"] == 1
    assert p2["fundamentals"]["derived_market_cap"] == 600_000_000.0
    assert len(p2["form4_transactions"]) == 1

    # Revenue frames cached on disk
    f1 = client.fetch_revenue_growth_frames(dt.date(2026, 12, 22))
    assert 12345 in f1
    first_frame_calls = counts["frames"]
    assert first_frame_calls == 4
    f2 = client.fetch_revenue_growth_frames(dt.date(2026, 12, 22))
    assert 12345 in f2
    assert counts["frames"] == first_frame_calls  # 100% cache hit!


def test_finra_regsho_disk_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"http": 0}
    sample_txt = "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n20261222|AAPL|400|0|1000|Q\n"

    class _FakeResp:
        status_code = 200
        text = sample_txt

    class _FakeSession:
        headers: dict[str, str] = {}

        def get(self, url: str, timeout: float = 15.0) -> _FakeResp:
            calls["http"] += 1
            return _FakeResp()

    monkeypatch.setattr(finra_short.requests, "Session", lambda: _FakeSession())
    cache_dir = tmp_path / "finra_regsho"
    r1 = finra_short.fetch_recent_finra_regsho(dt.date(2026, 12, 22), lookback_trading_days=3, cache_dir=cache_dir)
    assert len(r1) == 3
    assert calls["http"] == 3

    r2 = finra_short.fetch_recent_finra_regsho(dt.date(2026, 12, 22), lookback_trading_days=3, cache_dir=cache_dir)
    assert len(r2) == 3
    assert calls["http"] == 3  # Zero re-downloads!


def test_compute_market_breadth_regimes() -> None:
    healthy = {f"S{i}": _make_snap(f"S{i}", close=105, prev_close=100, sma50=95, sma200=90, high_52w=106, low_52w=70) for i in range(10)}
    b_h = compute_market_breadth(healthy)
    assert b_h["stocks_evaluated"] == 10
    assert b_h["pct_above_sma50"] == 100.0
    assert b_h["breadth_regime"] == "HEALTHY"
    assert b_h["near_52w_high_count"] == 10

    weak = {f"W{i}": _make_snap(f"W{i}", close=71, prev_close=75, sma50=95, sma200=90, high_52w=110, low_52w=70) for i in range(10)}
    b_w = compute_market_breadth(weak)
    assert b_w["pct_above_sma50"] == 0.0
    assert b_w["breadth_regime"] == "WEAK"
    assert b_w["near_52w_low_count"] == 10


def test_macro_calendar_expanded_fred_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    # 2026-12-22 -> US PCE Inflation is 2026-12-23 (1 day away)
    ev_pce = macro_earnings.get_upcoming_macro_events(dt.date(2026, 12, 22), horizon_days=3)
    assert any(e["event"] == "US PCE Inflation" and e["days_away"] == 1 for e in ev_pce)
    # 2027-01-06 -> NFP first Friday of Jan 2027 is Jan 8 (since Jan 1 is Friday!)
    ev_nfp = macro_earnings.get_upcoming_macro_events(dt.date(2027, 1, 6), horizon_days=3)
    assert any("Nonfarm Payrolls" in e["event"] and e["date"] == "2027-01-08" for e in ev_nfp)

    monkeypatch.setenv("FRED_API_KEY", "secret-fred-999")
    monkeypatch.setattr(macro_earnings, "load_env", lambda: None)
    series_vals = {"DGS10": 5.02, "BAMLH0A0HYM2": 4.85, "T10Y2Y": 0.42, "DTWEXBGS": 124.5}
    monkeypatch.setattr(macro_earnings, "_fetch_fred_latest", lambda sid, key, timeout=10.0: series_vals[sid])

    ctx = macro_earnings.fetch_macro_context(
        dt.date(2026, 12, 22),
        iwm_close=268.0,
        iwm_sma50=260.0,
        vix_fetcher=lambda: (17.0, "2026-12-22"),
        research_cache=rc,
        market_breadth={"stocks_evaluated": 5000, "pct_above_sma50": 58.0, "breadth_regime": "MIXED"},
    )
    assert ctx.ten_year_yield == 5.02
    assert ctx.hy_credit_spread == 4.85
    assert ctx.yield_curve_2s10s == 0.42
    assert ctx.usd_broad_index == 124.5
    assert ctx.credit_stress is True
    assert ctx.market_breadth is not None and ctx.market_breadth["stocks_evaluated"] == 5000
    assert any(e["event"] == "US PCE Inflation" for e in (ctx.upcoming_macro_events or []))

    # Error redaction across ALL FRED series
    def _boom(sid: str, key: str, timeout: float = 10.0) -> float | None:
        raise RuntimeError(f"failed url with api_key={key}")

    monkeypatch.setattr(macro_earnings, "_fetch_fred_latest", _boom)
    err_ctx = macro_earnings.fetch_macro_context(dt.date(2026, 12, 22), vix_fetcher=lambda: (None, None))
    joined = " | ".join(err_ctx.notes or [])
    assert "secret-fred-999" not in joined
    assert "api_key=" not in joined
    assert "FRED BAMLH0A0HYM2 unavailable: RuntimeError" in joined


def test_finnhub_stock_earnings_backfill_and_news_enrichment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc = ResearchCache(tmp_path / "research_cache.db")
    monkeypatch.setenv("FINNHUB_API_KEY", "secret-fh-111")
    monkeypatch.setattr(macro_earnings, "load_env", lambda: None)

    def _fake_finnhub(path: str, api_key: str, timeout: float = 10.0, **params: Any) -> Any:
        if path == "/stock/earnings":
            return [
                {"period": "2026-09-30", "actual": 2.10, "estimate": 1.98, "surprisePercent": 6.06},
                {"period": "2026-06-30", "actual": 2.02, "estimate": 1.89, "surprisePercent": 6.88},
            ]
        if path == "/company-news":
            return [
                {"datetime": 1797897600, "headline": "ACME wins $500M federal contract", "source": "Reuters", "url": "https://example.com/1"},
                {"datetime": 1797897500, "headline": "ACME wins $500M federal contract", "source": "Copy", "url": "https://example.com/dup"},
                {"datetime": 1797811200, "headline": "ACME raises FY27 revenue guidance", "source": "Bloomberg", "url": "https://example.com/2"},
            ]
        return []

    monkeypatch.setattr(macro_earnings, "_finnhub", _fake_finnhub)

    sig = {"source": "finnhub", "last_earnings_date": None, "next_earnings_date": "2027-01-27", "earnings_date_known": True}
    enriched = macro_earnings.enrich_earnings_with_history("ACME", sig, dt.date(2026, 12, 22), research_cache=rc, yahoo_ok=False)
    assert enriched["last_earnings_date"] == "2026-09-30"
    assert enriched["last_eps_actual"] == 2.10
    assert enriched["beat_streak"] == 2

    news = macro_earnings.fetch_finnhub_company_news("ACME", dt.date(2026, 12, 22))
    assert len(news) == 2  # Deduplicated!
    assert "federal contract" in news[0]["headline"]

    # Verify enrich_candidates attaches recent_news for stock buckets and skips Bucket 4 ETFs
    cpath = tmp_path / "candidates_2026-12-22.json"
    cpath.write_text(
        json.dumps({
            "run_date": "2026-12-22",
            "buckets": {
                "bucket_2": [{"ticker": "ACME", "bucket": 2, "direction": "LONG", "company_name": "Acme",
                              "sector": "Technology", "industry": "Software - Application", "sector_etf": "XLK",
                              "rel_perf": {}, "smallcap_sector_etf": "PSCT", "rel_perf_smallcap": {},
                              "industry_etf": "XSW", "rel_perf_industry": {}, "peer_valuation": {}}],
                "bucket_4": [{"ticker": "GLD", "bucket": 4, "direction": "LONG", "company_name": "SPDR Gold",
                              "sector": None, "industry": None, "sector_etf": "IWM",
                              "rel_perf": {}, "smallcap_sector_etf": None, "rel_perf_smallcap": {},
                              "industry_etf": None, "rel_perf_industry": {}, "peer_valuation": {}}],
            },
        }),
        encoding="utf-8",
    )

    class _NoopFetcher:
        def info(self, ticker: str) -> dict[str, Any]:
            return {}

        def closes(self, ticker: str, end: dt.date) -> list[tuple[str, float]]:
            return []

    enrich_candidates(cpath, fetcher=_NoopFetcher(), news_fetcher=lambda sym, end: macro_earnings.fetch_finnhub_company_news(sym, end))
    saved = json.loads(cpath.read_text(encoding="utf-8"))
    assert len(saved["buckets"]["bucket_2"][0]["recent_news"]) == 2
    assert "recent_news" not in saved["buckets"]["bucket_4"][0]


def test_daily_workflow_caches_new_research_stores() -> None:
    wf_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "equity-pulse-daily.yml"
    raw = wf_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    assert "equity-pulse/data/research_cache.db" in raw
    assert "equity-pulse/data/finra_regsho" in raw
    assert "equity-pulse/data/sec_frames" in raw
