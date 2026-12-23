"""Data-side fixes from research/2026-12-03-model-decision-review.md (items 1, 2, 9, 10, 15, 20). No network."""

from __future__ import annotations

import datetime as dt

from src.ingest.sec_edgar import (
    SecEdgarClient,
    extract_xbrl_fundamentals,
    forensic_applicability,
    latest_reported_calendar_quarter,
    ttm_flow,
)
from tests.test_sec_edgar import SAMPLE_FORM4_XML


def _dur(start: str, end: str, val: float, form: str = "10-Q", filed: str = "2026-11-01") -> dict:
    return {"start": start, "end": end, "val": val, "form": form, "filed": filed}


def _inst(end: str, val: float, form: str = "10-Q") -> dict:
    return {"end": end, "val": val, "form": form, "filed": "2026-11-01"}


REVENUE = [
    _dur("2024-01-01", "2024-12-31", 300, "10-K", "2025-02-20"),
    _dur("2024-01-01", "2024-09-30", 220, "10-Q", "2024-11-05"),
    _dur("2025-01-01", "2025-12-31", 400, "10-K", "2026-02-20"),
    _dur("2025-01-01", "2025-09-30", 290, "10-Q", "2025-11-05"),
    _dur("2025-07-01", "2025-09-30", 100, "10-Q", "2025-11-05"),
    _dur("2026-01-01", "2026-09-30", 360, "10-Q", "2026-11-05"),
    _dur("2026-04-01", "2026-06-30", 120, "10-Q", "2026-08-05"),
    _dur("2026-07-01", "2026-09-30", 130, "10-Q", "2026-11-05"),
    # the 2025 9-month figure repeated as a comparative in the 2026 10-Q, restated: the later filing wins
    _dur("2025-01-01", "2025-09-30", 290, "10-Q", "2026-11-05"),
]


def test_ttm_uses_last_four_quarters_not_last_two_annuals() -> None:
    ttm, prior, end, method = ttm_flow(REVENUE)
    assert (ttm, prior, end, method) == (470.0, 370.0, "2026-09-30", "4q")  # 400 + 360 - 290; 300 + 290 - 220


def _companyfacts(extra: dict | None = None) -> dict:
    g = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": REVENUE}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
            _dur("2025-01-01", "2025-12-31", -240, "10-K"),
            _dur("2025-01-01", "2025-09-30", -180),
            _dur("2026-01-01", "2026-09-30", -140),
        ]}},
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2026-09-30", 100)]}},
        "ShortTermInvestments": {"units": {"USD": [_inst("2025-12-31", 900, "10-K"), _inst("2026-09-30", 500)]}},
        "Assets": {"units": {"USD": [_inst("2026-09-30", 1000)]}},
    }
    g.update(extra or {})
    return {"facts": {"us-gaap": g, "dei": {}}}


def test_runway_counts_short_term_investments_and_quarter_growth_uses_3_month_values() -> None:
    f = extract_xbrl_fundamentals(_companyfacts(), market_cap=1e9, ref_price=10.0)
    assert f.ttm_revenue == 470.0 and f.ttm_method == "4q" and f.ttm_period_end == "2026-09-30"
    assert f.operating_cash_flow == -200.0  # -240 + -140 - -180
    assert f.short_term_investments == 500.0 and f.liquid_assets == 600.0
    assert f.cash_runway_quarters == 12.0  # 600 / (200 / 4); cash alone would read 2 quarters
    assert abs(f.qoq_revenue_growth - 10 / 120) < 1e-9
    assert abs(f.latest_quarter_yoy_growth - 0.30) < 1e-9


def test_combined_cash_tag_is_not_double_counted() -> None:
    f = extract_xbrl_fundamentals(_companyfacts({
        "CashCashEquivalentsAndShortTermInvestments": {"units": {"USD": [_inst("2026-09-30", 650)]}},
    }))
    assert f.liquid_assets == 650.0 and f.short_term_investments == 550.0


def test_revenue_uses_the_tag_with_the_newest_period() -> None:
    old_tag = [_dur("2020-01-01", "2020-12-31", 10, "10-K"), _dur("2021-01-01", "2021-12-31", 20, "10-K")]
    f = extract_xbrl_fundamentals(_companyfacts({
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": old_tag}},
        "Revenues": {"units": {"USD": REVENUE}},
    }))
    assert f.ttm_revenue == 470.0 and f.ttm_period_end == "2026-09-30"
    # ARVN's shape: the last annual only under Revenues, this year's quarters only under RevenueFromContract...
    annual_only = [e for e in REVENUE if e["form"] == "10-K"]
    quarters_only = [e for e in REVENUE if e["form"] == "10-Q"]
    g = extract_xbrl_fundamentals(_companyfacts({
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": quarters_only}},
        "Revenues": {"units": {"USD": annual_only}},
    }))
    assert (g.ttm_revenue, g.ttm_method) == (470.0, "4q")


def test_yahoo_next_date_fills_when_finnhub_has_none() -> None:
    import src.ingest.macro_earnings as m

    sig = m.merge_yahoo_earnings_date({"earnings_date_known": False}, 40, dt.date(2026, 12, 3))
    assert sig["next_earnings_date"] == "2027-01-12" and sig["earnings_date_source"] == "yahoo"


def test_forensic_applicability_by_sector() -> None:
    bank = forensic_applicability("6022", 5e8)
    assert bank["group"] == "financial" and not bank["altman_z"] and not bank["accrual"] and not bank["runway"]
    reit = forensic_applicability(6798, 2e8)
    assert reit["group"] == "real_estate" and not reit["altman_z"] and reit["runway"]
    bio = forensic_applicability("2834", None)
    assert bio["group"] == "biotech" and not bio["altman_z"] and not bio["accrual"] and bio["runway"]
    assert forensic_applicability("2834", 9e8)["altman_z"]  # commercial-stage pharma: every flag applies
    assert forensic_applicability("3674", 1e8)["group"] == "general"
    yahoo = forensic_applicability(None, 1e8, "Financial Services", "Banks - Regional")
    assert yahoo["group"] == "financial" and "Yahoo" in yahoo["basis"]


def test_latest_reported_calendar_quarter() -> None:
    assert latest_reported_calendar_quarter(dt.date(2026, 12, 3)) == (2026, 3)
    assert latest_reported_calendar_quarter(dt.date(2026, 2, 10)) == (2025, 3)
    assert latest_reported_calendar_quarter(dt.date(2026, 3, 1)) == (2025, 4)


class _Resp:
    def __init__(self, text: str = "", data: dict | None = None) -> None:
        self.text, self._data = text, data

    def json(self) -> dict:
        return self._data or {}


def _client(submissions: dict | Exception, max_errors: int = 0) -> SecEdgarClient:
    c = SecEdgarClient(user_agent="test test@example.com")
    c._cik_map = {"ACME": 123}
    fails = {"n": max_errors}

    def subs(_cik: int) -> dict:
        if isinstance(submissions, Exception):
            raise submissions
        return submissions

    def get(url: str) -> _Resp:
        if fails["n"] > 0:
            fails["n"] -= 1
            raise RuntimeError("boom")
        return _Resp(text=SAMPLE_FORM4_XML)

    c.fetch_submissions = subs  # type: ignore[method-assign]
    c._get = get  # type: ignore[method-assign]
    c.fetch_companyfacts = lambda _cik: _companyfacts()  # type: ignore[method-assign]
    return c


def test_sec_profile_reports_form4_coverage_and_sic() -> None:
    sub = {"sic": "2834", "sicDescription": "Pharmaceutical Preparations", "filings": {"recent": {
        "form": ["4", "4", "4", "8-K"],
        "filingDate": ["2026-12-02", "2026-11-30", "2026-11-25", "2026-12-01"],
        "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3", "0001-26-4"],
        "primaryDocument": ["x/f1.xml", "x/f2.xml", "x/f3.xml", "k.htm"],
        "items": ["", "", "", "2.02,9.01"],
    }}}
    prof = _client(sub, max_errors=1).fetch_ticker_sec_profile("ACME", dt.date(2026, 12, 3), max_form4_xmls=2)
    assert prof["sic"] == "2834" and prof["sic_description"] == "Pharmaceutical Preparations"
    assert prof["form4_filings_in_window"] == 3 and prof["form4_filings_parsed"] == 1
    assert "1 could not be read" in prof["form4_status"] and "were not read (cap 2)" in prof["form4_status"]
    assert prof["fundamentals_status"] == "ok"
    assert prof["eight_k_events"][0]["sentiment"] == "EARNINGS"


def test_sec_submissions_failure_marks_unknown_without_stopping_ingest() -> None:
    prof = _client(RuntimeError("503")).fetch_ticker_sec_profile("ACME", dt.date(2026, 12, 3))
    assert prof["has_sec_filings"] is None  # the universe gate only rejects False
    assert prof["form4_status"].startswith("SEC submissions fetch failed")


# --- Item 10: a mid-session run screens on the last completed session ------------------------------------------------

import pandas as pd  # noqa: E402

from src.ingest import macro_earnings as me  # noqa: E402
from src.ingest.market_data import drop_in_progress_bar, fetch_bulk_ohlcv_snapshots  # noqa: E402

UTC = dt.timezone.utc


def _ohlcv(last: str = "2026-12-03", n: int = 30, last_volume: float = 300_000.0) -> pd.DataFrame:
    idx = pd.bdate_range(end=last, periods=n)
    vol = [1_000_000.0] * (n - 1) + [last_volume]
    close = [10.0 + 0.01 * i for i in range(n - 1)] + [12.0]
    return pd.DataFrame({"Open": close, "High": [c + 0.1 for c in close], "Low": [c - 0.1 for c in close],
                         "Close": close, "Volume": vol}, index=idx)


def test_drop_in_progress_bar_only_during_the_session() -> None:
    df = _ohlcv()
    during = dt.datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # 10:00 New York
    out, dropped = drop_in_progress_bar(df, during)
    assert dropped and out.index[-1].date() == dt.date(2026, 12, 2)
    for when in (dt.datetime(2026, 12, 3, 13, 0, tzinfo=UTC),   # 08:00, before the open: no bar for today yet
                 dt.datetime(2026, 12, 3, 21, 30, tzinfo=UTC),  # 16:30, after the close: today's bar is final
                 dt.datetime(2026, 12, 5, 15, 0, tzinfo=UTC)):  # Saturday
        assert drop_in_progress_bar(df, when) == (df, False)
    # a holiday mid-session: the newest bar is yesterday's, nothing dropped
    assert drop_in_progress_bar(_ohlcv(last="2026-12-02"), during)[1] is False


def test_bulk_snapshot_mid_session_uses_yesterdays_completed_bar(monkeypatch) -> None:
    import yfinance

    monkeypatch.setattr(yfinance, "download", lambda **kw: _ohlcv())
    during = dt.datetime(2026, 12, 3, 18, 30, tzinfo=UTC)  # 13:30 New York, the retry run
    snap = fetch_bulk_ohlcv_snapshots(["ACME"], chunk_pause_sec=0, now=during)["ACME"]
    assert snap.as_of == "2026-12-02" and snap.dropped_in_progress_bar
    assert snap.rvol_20d == 1.0  # the partial-volume bar (0.3x) is not read as today's volume
    assert snap.recent_ohlc[-1]["date"] == "2026-12-02" and len(snap.recent_ohlc) == 15
    after = fetch_bulk_ohlcv_snapshots(["ACME"], chunk_pause_sec=0, now=dt.datetime(2026, 12, 3, 22, 0, tzinfo=UTC))
    assert after["ACME"].as_of == "2026-12-03" and not after["ACME"].dropped_in_progress_bar


# --- Item 9: VIX, earnings dates, estimate revisions -----------------------------------------------------------------

def test_vix_from_yahoo_without_a_key(monkeypatch) -> None:
    monkeypatch.setenv("FRED_API_KEY", "")
    m = me.fetch_macro_context(dt.date(2026, 12, 3), 270.0, 276.0, vix_fetcher=lambda: (18.96, "2026-12-03"))
    assert (m.vix, m.vix_source, m.vix_as_of) == (18.96, "yahoo ^VIX", "2026-12-03")
    assert m.choppy_regime  # IWM below its 50-day
    m2 = me.fetch_macro_context(dt.date(2026, 12, 3), 280.0, 276.0, vix_fetcher=lambda: (31.0, "2026-12-03"))
    assert m2.choppy_regime and not m2.iwm_below_sma50  # VIX above 25 now counts
    m3 = me.fetch_macro_context(dt.date(2026, 12, 3), 280.0, 276.0, vix_fetcher=lambda: (None, None))
    assert m3.vix is None and any("VIX unavailable" in n for n in m3.notes)


class _J:
    def __init__(self, data) -> None:
        self._d = data

    def raise_for_status(self) -> None:
        if isinstance(self._d, Exception):
            raise self._d

    def json(self):
        return self._d


def test_finnhub_dates_surprise_and_unknown_states(monkeypatch) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "k")
    monkeypatch.setattr(me, "_LIMITER", me._MinuteLimiter(0))
    cal = {"ACME": [
        {"symbol": "ACME", "date": "2026-11-20", "hour": "amc", "epsActual": 0.55, "epsEstimate": 0.50},
        {"symbol": "ACME", "date": "2026-12-10", "hour": "bmo", "epsActual": None, "epsEstimate": 0.6},
    ], "OLDCO": [{"symbol": "OLDCO", "date": "2026-10-01", "hour": "", "epsActual": -0.1, "epsEstimate": -0.2}]}
    sig = me.fetch_finnhub_earnings_signal("ACME", dt.date(2026, 12, 3), calendar=cal)
    assert sig["days_to_earnings"] == 7 and sig["earnings_date_known"] and sig["earnings_date_source"] == "finnhub"
    assert sig["last_earnings_date"] == "2026-11-20" and sig["last_eps_surprise_pct"] == 10.0
    assert sig["eps_revision_direction"] == "UNKNOWN" and sig["eps_revision_known"] is False  # filled separately
    old = me.fetch_finnhub_earnings_signal("OLDCO", dt.date(2026, 12, 3), calendar=cal)
    assert not old["earnings_date_known"] and old["earnings_date_status"].startswith("none scheduled")
    assert old["last_eps_surprise_pct"] == 50.0
    # not in the bulk calendar: one per-ticker call; a failure is "unknown" with the reason
    monkeypatch.setattr(me, "_http_get", lambda *a, **k: _J(RuntimeError("429")))
    miss = me.fetch_finnhub_earnings_signal("NEWCO", dt.date(2026, 12, 3), calendar=cal)
    assert miss["earnings_date_status"].startswith("unknown: Finnhub calendar call failed")
    # Yahoo's date fills in when Finnhub has none
    assert me.merge_yahoo_earnings_date(miss, 12)["earnings_date_source"] == "yahoo"
    monkeypatch.setenv("FINNHUB_API_KEY", "")
    assert me.fetch_finnhub_earnings_signal("ACME", dt.date(2026, 12, 3))["earnings_date_status"].startswith("unknown")


def test_eps_revision_from_the_30_day_consensus_change() -> None:
    up = me.classify_eps_trend({"0q": {"current": 0.36, "30daysAgo": 0.35}})
    assert up["eps_revision_direction"] == "UP" and up["eps_revision_known"]
    assert up["eps_revision_detail"]["change_pct"] == 2.86
    assert me.classify_eps_trend({"0q": {"current": 0.35, "30daysAgo": 0.3502}})["eps_revision_direction"] == "NEUTRAL"
    down = me.classify_eps_trend({"0q": {"current": None, "30daysAgo": None}, "0y": {"current": 1.0, "30daysAgo": 1.2}})
    assert down["eps_revision_direction"] == "DOWN" and down["eps_revision_detail"]["period"] == "0y"
    none = me.classify_eps_trend({})
    assert none["eps_revision_direction"] == "UNKNOWN" and not none["eps_revision_known"]


def _bars(rows: list[tuple[str, float, float]]) -> list[dict]:
    return [{"date": d, "open": o, "close": c} for d, o, c in rows]


def test_failed_earnings_reaction_and_pead() -> None:
    base = [("2026-11-24", 10, 10), ("2026-11-25", 10, 10), ("2026-11-26", 10, 10)]
    # after-close report on 11-26: reaction is 11-27; gapped up 5%, closed below the prior close -> failed
    failed = me.earnings_reaction(_bars(base + [("2026-11-27", 10.5, 9.8), ("2026-11-30", 9.7, 9.6)]),
                                  "2026-11-26", "amc", 8.0)
    assert failed["failed_earnings_reaction"] and failed["earnings_reaction_date"] == "2026-11-27"
    assert not failed["is_pead"]
    # before-open report on 11-27, beat, +6% on the day and still above -> drift setup
    pead = me.earnings_reaction(_bars(base + [("2026-11-27", 10.4, 10.6), ("2026-11-30", 10.6, 10.7)]),
                                "2026-11-27", "bmo", 5.0)
    assert pead["is_pead"] and not pead["failed_earnings_reaction"] and pead["earnings_reaction_return"] == 0.06
    # beat but fell 4%: failed
    assert me.earnings_reaction(_bars(base + [("2026-11-27", 10, 9.6)]), "2026-11-27", "bmo", 3.0)[
        "failed_earnings_reaction"]
    # a report older than the bars we hold is not judged
    assert me.earnings_reaction(_bars(base), "2026-10-01", "bmo", 3.0)["earnings_reaction_date"] is None


# --- Item 15: fundamentals-first pre-screen ------------------------------------------------------------------------

def test_fundamental_prescreen_picks_quiet_growers_without_a_price_trigger() -> None:
    from src.config import load_universe_config
    from src.ingest.universe import select_fundamental_prescreen

    cfg = load_universe_config()

    def snap(close, sma50, sma200, addv=5e6):
        return {"close": close, "sma50": sma50, "sma200": sma200, "avg_dollar_vol_20d": addv}

    snaps = {"GROW": snap(20, 19, 15), "FAST": snap(30, 25, 20), "DOWN": snap(10, 12, 14), "THIN": snap(20, 19, 15, 1e5),
             "SLOW": snap(20, 19, 15), "TAKEN": snap(20, 19, 15)}
    growth = {"GROW": {"yoy": 0.25, "period": "CY2026Q3"}, "FAST": {"yoy": 3.0, "period": "CY2026Q3"},
              "DOWN": {"yoy": 0.5}, "THIN": {"yoy": 0.5}, "SLOW": {"yoy": 0.05}, "TAKEN": {"yoy": 0.9},
              "NOBARS": {"yoy": 0.9}}
    out = select_fundamental_prescreen(snaps, growth, cfg, slots=5, exclude={"TAKEN"})
    assert [o["ticker"] for o in out] == ["FAST", "GROW"]
    assert out[0]["tags"] == ["b3_fundamental_growth_long"] and out[0]["pass1_score"] == 60.0
    assert select_fundamental_prescreen(snaps, growth, cfg, slots=1)[0]["ticker"] == "FAST"


# --- cmd_ingest wiring: time budget, estimated float, earnings fields --------------------------------------------

# --- Items 1 and 2: every candidate carries the filing data; sector guard on bucket 3 shorts --------------------------

from tests.test_screeners import _base_record  # noqa: E402

CONTEXT_KEYS = {"sec", "fundamentals", "fundamentals_status", "dilution", "short_interest", "earnings",
                "earnings_date_known", "eps_revision_known", "float_estimated", "forensic_applicability", "pass1",
                "data_gaps"}


def _rich_record() -> dict:
    rec = _base_record()
    rec["sec"]["form4_transactions"] = [
        {"insider_name": f"Insider {i}", "insider_title": "", "is_officer": i % 2 == 0, "is_director": True,
         "transaction_date": f"2026-11-{10 + i:02d}", "transaction_code": "P" if i < 3 else "S", "shares": 1000,
         "price": 10.0, "value_usd": 10_000.0, "is_10b5_1": i == 5, "filing_url": f"u{i}"}
        for i in range(18)
    ]
    rec["sec"]["form4_status"] = "parsed 18 of 18 Form 4 filings from the last 14 days"
    rec["sec"]["sic"] = "3674"
    return rec


def test_all_three_buckets_carry_the_same_filing_blocks() -> None:
    from src.config import load_universe_config
    from src.screener.bucket_breakouts import score_bucket_1
    from src.screener.bucket_fundamentals import score_bucket_3
    from src.screener.bucket_swings import score_bucket_2

    cfg = load_universe_config()
    rec = _rich_record()
    rec["sec"]["fundamentals"] = {"ttm_revenue": 1e8, "altman_z": 1.2, "accrual_ratio": 0.0}
    cands = score_bucket_1(rec, cfg) + score_bucket_2(rec, cfg) + score_bucket_3(rec, cfg)
    assert {c["bucket"] for c in cands} == {1, 2, 3}
    for c in cands:
        assert CONTEXT_KEYS <= set(c), c["bucket"]
        f4 = c["sec"]["form4_transactions"]
        assert len(f4) == 15 and c["sec"]["form4_transactions_total"] == 18
        assert f4[0]["date"] == "2026-11-27" and f4[0]["who"] == "Insider 17"  # newest first
        assert set(f4[0]) >= {"who", "role", "code", "code_meaning", "is_10b5_1", "value_usd", "date"}
        assert "showing the newest 15 of 18" in c["sec"]["form4_status"]
        assert c["sec"]["eight_k_events"][0]["item_meanings"] == ["material agreement signed"]
        assert c["sec"]["insider_summary"]["open_market_buys"] == 3
        assert c["dilution"]["has_active_shelf_90d"] is True
        assert c["short_interest"]["ftd_spike"] is True
        assert c["earnings_date_known"] is True  # 20 days out in the fixture
        assert "eps_revision" in c["data_gaps"]  # the fixture says UP but has no known source -> listed as a gap


def test_missing_blocks_are_null_with_a_reason() -> None:
    from src.screener.context import candidate_context

    ctx = candidate_context({"ticker": "X", "market": {"close": 5.0}})
    assert ctx["fundamentals"] is None and ctx["dilution"] is None and ctx["short_interest"] is None
    assert {"sec", "fundamentals", "dilution", "short_interest", "earnings", "earnings_date", "float"} <= set(
        ctx["data_gaps"])
    assert ctx["earnings_date_known"] is False and ctx["earnings"]["eps_revision_direction"] == "UNKNOWN"


def test_bucket3_short_does_not_fire_on_a_flag_that_does_not_fit_the_sector() -> None:
    from src.config import load_universe_config
    from src.screener.bucket_fundamentals import score_bucket_3

    cfg = load_universe_config()
    bank = _base_record()
    bank["sec"]["sic"] = "6022"
    bank["sec"]["fundamentals"] = {"ttm_revenue": 4e8, "altman_z": 0.3, "accrual_ratio": 0.12}
    assert [c for c in score_bucket_3(bank, cfg) if c["direction"] == "SHORT"] == []

    biotech = _base_record()
    biotech["sec"]["sic"] = "2836"
    biotech["sec"]["fundamentals"] = {"ttm_revenue": None, "altman_z": -4.0, "accrual_ratio": 0.0,
                                      "cash_runway_quarters": 20.0}
    assert [c for c in score_bucket_3(biotech, cfg) if c["direction"] == "SHORT"] == []
    # the runway flag still fits a biotech: it fires, and the Altman Z flag that tripped is listed as not counted
    biotech["sec"]["fundamentals"]["cash_runway_quarters"] = 2.0
    biotech["sec"]["fundamentals"]["liquid_assets"] = 3e7
    short = [c for c in score_bucket_3(biotech, cfg) if c["direction"] == "SHORT"][0]
    assert not any("Altman" in r for r in short["reasons"]) and any("runway" in r for r in short["reasons"])
    assert any("Not counted for this sector (biotech" in w and "altman_z" in w for w in short["warnings"])
    flags = {f["flag"]: f for f in short["forensic_flags"]}
    assert flags["altman_z"]["tripped"] and not flags["altman_z"]["applies"]

    plain = _base_record()
    plain["sec"]["sic"] = "3674"
    plain["sec"]["fundamentals"] = {"ttm_revenue": 4e8, "altman_z": 0.3}
    assert any("Altman" in r for c in score_bucket_3(plain, cfg) for r in c["reasons"])


# --- Item 20: small-cap sector fund, industry fund and peer valuation, large-cap comparison kept --------------------

def test_enrich_adds_smallcap_industry_and_peer_valuation(tmp_path) -> None:
    import json as _json

    from src.enrich import enrich_candidates
    from tests.test_enrich import FakeFetcher, _first, _series, _write

    p = _write(tmp_path, ["BIO", "ODD"])
    infos = {
        "BIO": {"longName": "Bio Co", "sector": "Healthcare", "industry": "Biotechnology", "trailingEps": -1.2,
                "priceToSalesTrailing12Months": 8.456, "priceToBook": 2.1},
        "ODD": {"longName": "Odd Co", "sector": "Real Estate", "industry": "Something New", "trailingPE": 14.0},
        "PSCH": {"trailingPE": 25.98}, "XBI": {}, "XLV": {"trailingPE": 22.0, "priceToBook": 4.0},
    }
    series = {t: _series(110, 100, 50) for t in ("BIO", "ODD")}
    series.update({"XLV": _series(102, 100, 100), "PSCH": _series(105, 100, 100), "XBI": _series(120, 100, 100),
                   "XLRE": _series(101, 100, 100)})
    enrich_candidates(p, FakeFetcher(infos, series))
    bio, odd = _first(p)
    assert bio["sector_etf"] == "XLV" and bio["rel_perf"]["1m"] == {"stock": 0.1, "etf": 0.02}  # large-cap kept
    assert bio["smallcap_sector_etf"] == "PSCH" and bio["rel_perf_smallcap"]["1m"] == {"stock": 0.1, "etf": 0.05}
    assert bio["industry_etf"] == "XBI" and bio["rel_perf_industry"]["1m"] == {"stock": 0.1, "etf": 0.2}
    pv = bio["peer_valuation"]
    assert pv["stock"]["price_to_sales"] == 8.46 and pv["stock"]["trailing_pe"] is None
    assert pv["funds"]["smallcap_sector"] == {"etf": "PSCH", "trailing_pe": 25.98, "price_to_book": None}
    assert "trailing earnings are negative" in pv["note"]
    assert odd["smallcap_sector_etf"] is None and odd["rel_perf_smallcap"]["unavailable"].startswith("no small-cap")
    assert odd["industry_etf"] is None and "no industry fund" in odd["rel_perf_industry"]["unavailable"]
    assert odd["peer_valuation"]["stock"]["trailing_pe"] == 14.0
    assert _json.loads(p.read_text(encoding="utf-8"))  # still valid JSON


def _run_ingest(monkeypatch, tmp_path, budget: float) -> dict:
    import json as _json

    from src import cli
    from src.ingest.market_data import MarketCacheStore, compute_ohlcv_metrics

    snaps = {t: compute_ohlcv_metrics(t, _ohlcv(last="2026-12-02")) for t in ("AAA", "BBB", "IWM", "SPY")}
    snaps["AAA"].market_cap, snaps["AAA"].float_shares = 5e8, 4e7  # BBB: Yahoo had nothing, SEC fills market cap and float

    class FakeSec:
        def fetch_ticker_sec_profile(self, ticker, **kw):
            return {"cik": 1, "has_sec_filings": True, "has_recent_24h_filing": False, "form4_transactions": [],
                    "eight_k_events": [], "dilution": {}, "sec_urls": [], "form4_status": "x",
                    "fundamentals": {"derived_market_cap": 2e8, "shares_outstanding": 9e6}}

    db = MarketCacheStore(tmp_path / "cache.db")
    monkeypatch.setattr(cli, "SecEdgarClient", FakeSec)
    monkeypatch.setattr(cli, "MarketCacheStore", lambda: db)
    monkeypatch.setattr(cli, "fetch_recent_finra_regsho", lambda *a, **k: [])
    monkeypatch.setattr(cli, "fetch_recent_sec_ftd", lambda *a, **k: {})  # no network, no write to the real data dir
    monkeypatch.setattr(cli, "fetch_recent_finra_ats", lambda *a, **k: {})  # no network, no write to the real data dir
    monkeypatch.setattr(cli, "fetch_batch_market_snapshots", lambda tickers: snaps)
    monkeypatch.setattr(cli, "_build_yf_session", lambda: None)
    monkeypatch.setattr(cli, "fetch_finnhub_calendar_bulk", lambda as_of: None)
    monkeypatch.setattr(cli, "fetch_eps_revision", lambda sym, session=None: me.classify_eps_trend({}))
    monkeypatch.setattr(cli, "fetch_macro_context", lambda **kw: me.MacroContext(as_of="2026-12-03"))
    monkeypatch.setenv("FINNHUB_API_KEY", "")
    args = cli.build_parser().parse_args(["ingest", "--date", "2026-12-03", "--tickers", "AAA,BBB", "--skip-options",
                                          "--pass2-budget-sec", str(budget)])
    assert cli.cmd_ingest(args) == 0
    return {t: r for t, r in db.load_records("2026-12-03").items()}, _json


def test_ingest_marks_estimated_float_and_unknown_earnings(monkeypatch, tmp_path, capsys) -> None:
    recs, _ = _run_ingest(monkeypatch, tmp_path, budget=600)
    bbb = recs["BBB"]
    assert bbb["market"]["float_estimated"] is True and bbb["market"]["float_shares"] == 9e6
    assert recs["AAA"]["market"]["float_estimated"] is False
    e = bbb["earnings"]
    assert e["earnings_date_known"] is False and e["eps_revision_known"] is False
    assert e["eps_revision_direction"] == "UNKNOWN" and "failed_earnings_reaction" in e and "is_pead" in e


def test_ingest_time_budget_never_cuts_below_the_floor(monkeypatch, tmp_path, capsys) -> None:
    import json as _json

    from src import cli

    class Clock:  # each reading is 100 s later: past the 150 s budget at once
        t = 0.0

        def monotonic(self) -> float:
            self.t += 100.0
            return self.t

    monkeypatch.setattr(cli, "time", Clock())
    monkeypatch.setattr(cli, "PASS2_MIN_ENRICH", 2)
    _run_ingest(monkeypatch, tmp_path, budget=150)
    out = _json.loads(capsys.readouterr().out)
    assert (out["ingested_tickers"], out["pass2_cut_by_time_budget"]) == (2, 0)


def test_ingest_floor_has_a_hard_stop_and_records_the_shortfall(monkeypatch, tmp_path, capsys) -> None:
    # Re-read finding 5: slow SEC or Yahoo must not push the floor into ingest's stage limit (an outage day).
    import json as _json

    from src import cli

    class Clock:  # each reading is 100 s later
        t = 0.0

        def monotonic(self) -> float:
            self.t += 100.0
            return self.t

    import time as _time

    monkeypatch.setattr(cli, "time", Clock())
    monkeypatch.setattr(cli, "PASS2_MIN_ENRICH", 120)  # far above the two-ticker fixture
    # Sol audit finding 6: the hard stop is ingest's own stage limit running out, not budget + 10 min
    monkeypatch.setattr(cli, "_post_enrich_estimate", lambda *a: 60.0)
    monkeypatch.setenv("EP_INGEST_STAGE_DEADLINE", str(_time.time() + 250))  # the first name would overrun it
    recs, _ = _run_ingest(monkeypatch, tmp_path, budget=50)
    out = _json.loads(capsys.readouterr().out)
    assert out["pass2_floor_shortfall"] >= 1 and out["pass2_cut_by_time_budget"] >= 1
    assert out["ingested_tickers"] + out["pass2_cut_by_time_budget"] == 2  # what was enriched is kept


def test_ingest_time_budget_drops_the_lowest_ranked_whole(monkeypatch, tmp_path, capsys) -> None:
    import json as _json

    from src import cli

    class Clock:  # each reading is 100 s later
        t = 0.0

        def monotonic(self) -> float:
            self.t += 100.0
            return self.t

    monkeypatch.setattr(cli, "time", Clock())
    monkeypatch.setattr(cli, "PASS2_MIN_ENRICH", 1)  # the two-ticker fixture sits under the real floor of 120
    recs, _ = _run_ingest(monkeypatch, tmp_path, budget=150)
    out = _json.loads(capsys.readouterr().out)
    assert (out["ingested_tickers"], out["pass2_cut_by_time_budget"]) == (1, 1)
    assert "AAA" in recs and "BBB" not in recs  # tickers run in rank order; the lowest-ranked is dropped whole
