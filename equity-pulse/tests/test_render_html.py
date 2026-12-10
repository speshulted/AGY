"""Hermetic tests for the Equity Pulse graphic HTML web dashboard generator."""

import json
from pathlib import Path

from src.ledger.store import judge_reading
from src.render_html import render_report_html, write_report_dashboard

SAMPLE_MD = """# Equity Pulse Daily Research Brief — 2026-11-20

## Plain-English Summary
- **Market Mood**: Broad small-cap trend is steady.

## Investing Recommendations (Long)

### [LONG] MSFT — Bucket 3 (1-6m+)
- **Plain-English Takeaway**: Strong free cash flow and 17.8% revenue growth in an uptrend.
- **Ref Price**: $484.52 | **RVOL**: 1.57x | **Market Cap**: $3,598,139,523,072
- **Entry Zone**: $469.98 - $499.06 | **Stop Price**: $426.38 | **Target Price**: $629.88 (R:R 2.50)
- **Deterministic Drivers**: Quality Growth Investing: TTM rev growth=17.8%
- **How this fails (Invalidation)**: Break below $426.38.

## Short Recommendations

### [SHORT] ABEO — Bucket 3 (1-6m+)
- **Plain-English Takeaway**: Accounting profits far ahead of cash flow with active S-3 shelf.
- **Ref Price**: $2.42 | **RVOL**: 1.86x | **Market Cap**: $165,305,088
- **Entry Zone**: $2.35 - $2.49 | **Stop Price**: $2.71 | **Target Price**: $1.69 (R:R 2.52)
- **Deterministic Drivers**: Accrual divergence 85.8%; Cash runway 3.5q
- **Risk Flags**: BABY-SHELF CAP (<$75M float)
- **Squeeze / Upside Hazard**: Monitor float liquidity.
"""

SAMPLE_CANDS = {
    "run_date": "2026-11-20",
    "macro": {"choppy_regime": False},
    "stats": {"total_loaded": 136, "passed_universe": 15, "rejected": {"TINY": "below_min_market_cap"}},
    "previous_day_accuracy": {
        "previous_run_date": "2026-11-19",
        "beat_rate_pct": 66.7,
        "mean_excess_pct": 2.67,
        "plain_english_summary": "2/3 prior calls beat IWM after costs.",
        "items": [
            {
                "ticker": "GRWT",
                "direction": "LONG",
                "bucket": 3,
                "ref_price": 100.0,
                "latest_price": 104.0,
                "next_day_return_pct": 4.0,
                "verdict": "BEAT",
                "outcome_status": "OPEN",
            }
        ],
    },
    "buckets": {
        "bucket_1": [],
        "bucket_2": [],
        "bucket_3": [
            {"ticker": "MSFT", "direction": "LONG", "score": 82.0, "market_cap": 3_598_139_523_072, "sec_urls": ["https://www.sec.gov/example"]},
            {"ticker": "ABEO", "direction": "SHORT", "score": 95.0, "market_cap": 165_305_088, "sec_urls": []},
        ],
    },
}


def test_render_html_includes_dual_strategy_svg_ladders_and_accuracy(tmp_path: Path) -> None:
    rep = tmp_path / "2026-11-20.md"
    cand = tmp_path / "candidates_2026-11-20.json"
    rep.write_text(SAMPLE_MD, encoding="utf-8")
    cand.write_text(json.dumps(SAMPLE_CANDS), encoding="utf-8")

    dated_html, index_html = write_report_dashboard(rep, cand, output_dir=tmp_path)
    assert dated_html.exists() and index_html.exists()
    content = dated_html.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert "INVESTING LONG" in content
    assert "MSFT" in content and "ABEO" in content
    assert "ladder-svg" in content and "chart-svg" in content
    assert "Prior-Day Recommendation Accuracy Review" in content
    assert "66.7%" in content and "BEAT" in content
    assert "TINY" in content
    assert "blocklist" not in content.lower()
    assert "<title>equity pulse</title>" in content
    assert "Research only. Not advice; nothing here places a trade." in content


def _card(ticker: str, bucket: int = 1, horizon: str = "1-5d") -> str:
    return (
        f"### [LONG] {ticker} — Bucket {bucket} ({horizon})\n"
        f"- **Plain-English Takeaway**: {ticker} is moving on heavy volume.\n"
        "- **Ref Price**: $25.00 | **RVOL**: 2.80x | **Market Cap**: $250,000,000\n"
        "- **Entry Zone**: $24.75 - $25.25 | **Stop Price**: $23.00 | **Target Price**: $30.00 (R:R 2.50)\n"
        "- **Deterministic Drivers**: breakout\n"
        "- **How this fails (Invalidation)**: Break below $23.00.\n\n"
    )


def test_two_long_cards_render_every_field_of_the_target_look() -> None:
    md = "# Brief\n\n## Investing Recommendations (Long)\n\n" + _card("AAAA") + _card("BBBB", 3, "1-6m+")
    cands = {"run_date": "2026-12-02", "buckets": {"bucket_1": [{"ticker": "AAAA", "direction": "LONG", "market_cap": 250_000_000}],
                                                    "bucket_2": [], "bucket_3": [{"ticker": "BBBB", "direction": "LONG", "market_cap": 3_000_000_000}]}}
    doc = render_report_html(md, cands)
    assert doc.count("INVESTING LONG</span>") == 2
    assert doc.count('<article class="card"') == 2
    for needle in ("Reward / Risk", "Plain-English Takeaway", "Entry Zone", "Market Cap", "Volume vs usual", "Why it was picked:", "ladder-svg",
                   "Stop $23.00", "Ref $25.00", "Target $30.00", "1-5d", "1-6m+", "$24.75–$25.25", "2.80x"):
        assert needle in doc, needle


def test_zero_candidate_fixture_renders_no_setups_and_zero_cards() -> None:
    md = "# Brief\n\n## Plain-English Summary\nNo setups passed today's screen.\n"
    doc = render_report_html(md, {"run_date": "2026-12-02", "buckets": {"bucket_1": [], "bucket_2": [], "bucket_3": []}})
    assert "No setups" in doc
    assert doc.count('<article class="card"') == 0


def _scorecard(with_shadow: bool) -> dict:
    cur = judge_reading([0.01, -0.02, 0.03], {"2026-12-02", "2026-12-03"}, 20, 10)
    cur["since_text"] = "setup since 2026-12-02"
    shadow = judge_reading([0.01] * 3, {"2026-12-02"}, 20, 10)
    shadow["has_rows"] = with_shadow
    return {
        "buckets": {
            "bucket_1": {
                "n_closed": 3, "n_beat": 2, "pct_beat": 66.7, "mean_excess": 0.0067, "too_few": True, "min_closed": 20,
                "no_entry": 1, "data_gap": 1, "long": {"n": 2, "mean": 0.02}, "short": {"n": 1, "mean": -0.02},
                "short_note": "paper only: borrowing cost and availability are not modelled",
                "current_setup": cur, "screen_alone": shadow if with_shadow else judge_reading([], set(), 20, 10) | {"has_rows": False},
            }
        }
    }


def test_scorecard_block_shows_current_setup_screen_alone_and_short_caveat() -> None:
    doc = render_report_html("# Brief\n", {"run_date": "2026-12-02", "buckets": {}}, ctx={"scorecard": _scorecard(True)})
    low = doc.lower()
    assert "screen alone" in low
    assert "paper only: borrowing cost and availability are not modelled" in doc
    assert "too few to judge yet (3 of 20 picks closed): no information either way, not a warning sign" in doc
    assert "1 never priced" in doc and "closed on last price" in doc


def test_scorecard_without_shadow_rows_has_no_screen_alone_line() -> None:
    doc = render_report_html("# Brief\n", {"run_date": "2026-12-02", "buckets": {}}, ctx={"scorecard": _scorecard(False)})
    assert "screen alone" not in doc.lower()


def test_banners_footer_status_and_checks_render() -> None:
    ctx = {"banners": ["Market data didn't load this morning (2026-12-02), so there's no brief today."], "only_banner": True,
           "status": {"line": "Built 07:41 ET · 3,912 stocks priced", "days": [("2026-12-01", "brief")]},
           "checks": ["No run line for 2026-11-30."], "run_date": "2026-12-02"}
    doc = render_report_html("", None, ctx=ctx)
    assert "Market data didn&#x27;t load this morning (2026-12-02)" in doc
    assert doc.count('<article class="card"') == 0 and "Candidate Score Comparison" not in doc
    assert "Built 07:41 ET" in doc and "No run line for 2026-11-30." in doc
    ok = render_report_html("", None, ctx={"checks": [], "run_date": "2026-12-02"})
    assert "Checks: all passing" in ok


def test_page_carries_run_date_and_hidden_stale_banner() -> None:
    doc = render_report_html("# Brief\n", {"run_date": "2000-01-03", "buckets": {}})
    assert 'data-run-date="2000-01-03"' in doc
    assert "Today's brief isn't out yet. This is the latest one." in doc
    assert 'id="stale-banner" class="banner stale" hidden' in doc
    assert "Intl.DateTimeFormat" in doc and "America/New_York" in doc
    # Daniel, 2026-12-10 ("What is this word vomit?"): a day picked from the date bar is never "late",
    # and the header reads as a date, not a title plus "Run Date:" plus jargon.
    assert r"/\d{4}-\d{2}-\d{2}\.html$/.test(location.pathname)) return;" in doc
    assert "<h1>Mon, Jan 3, 2000</h1>" in doc and "Run Date:" not in doc and "REGIME" not in doc


def test_card_with_enrichment_shows_name_sector_returns_and_yahoo_link() -> None:
    md = "# Brief\n\n## Investing Recommendations (Long)\n\n" + _card("AAAA")
    cands = {"run_date": "2026-12-02", "buckets": {"bucket_1": [{
        "ticker": "AAAA", "direction": "LONG", "market_cap": 250_000_000,
        "company_name": "Alpha Corp", "sector": "Technology", "industry": "Software", "sector_etf": "XLK",
        "rel_perf": {"1m": {"stock": 0.082, "etf": 0.021}, "3m": {"stock": -0.05, "etf": 0.04}}}], "bucket_2": [], "bucket_3": []}}
    doc = render_report_html(md, cands)
    assert "Alpha Corp" in doc and "Technology · Software" in doc
    assert "Industry check" in doc
    assert "1 month: stock +8.2% vs Technology (XLK) +2.1%" in doc
    assert "3 months: stock -5.0% vs Technology (XLK) +4.0%" in doc
    assert doc.count('href="https://finance.yahoo.com/quote/AAAA" target="_blank" rel="noopener"') == 2
    assert ">Chart</a>" in doc and "color-scheme: dark" in doc


def test_card_without_enrichment_shows_no_industry_check() -> None:
    md = "# Brief\n\n## Investing Recommendations (Long)\n\n" + _card("AAAA")
    cands = {"run_date": "2026-12-02", "buckets": {"bucket_1": [{"ticker": "AAAA", "direction": "LONG"}], "bucket_2": [], "bucket_3": []}}
    doc = render_report_html(md, cands)
    assert '<div class="co-check">' not in doc and '<div class="co-name">' not in doc and '<div class="co-sector">' not in doc
    assert "Industry check" not in doc


def test_date_bar_is_one_control_and_old_pages_learn_newer_dates(tmp_path: Path) -> None:
    """Daniel, 2026-12-10: newer dates vanished on an old page, and a chip per run grows forever. The bar is
    Older / a dropdown / Newer / Latest, and every page fetches the shared dates.html, rewritten on each write
    (an .html file: the Life OS server serves only .html)."""
    import re

    from src.render_html import write_html_pages

    md = "# Brief\n"
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        doc = render_report_html(md, {"run_date": day}, available_dates=["2026-12-01", "2026-12-02", "2026-12-03"][: int(day[-1])])
        write_html_pages(doc, day, tmp_path)
    old = (tmp_path / "2026-12-01.html").read_text(encoding="utf-8")
    assert "date-chip" not in old and '<select class="date-pick"' in old and "fetch('dates.html'" in old
    assert len(re.findall(r'class="date-step', old)) == 3  # Older, Newer, Latest: fixed, however many runs
    shared = (tmp_path / "dates.html").read_text(encoding="utf-8")  # the old page learns 12-02 and 12-03
    assert '<script id="ep-dates" type="application/json">["2026-12-03", "2026-12-02", "2026-12-01"]</script>' in shared
    assert sorted(p.name for p in tmp_path.glob("????-??-??.html")) == ["2026-12-01.html", "2026-12-02.html", "2026-12-03.html"]

    mid = render_report_html(md, {"run_date": "2026-12-02"}, available_dates=["2026-12-01", "2026-12-02", "2026-12-03"])
    assert 'href="2026-12-01.html">&lsaquo; Older' in mid and 'href="2026-12-03.html">Newer &rsaquo;' in mid
    assert 'href="index.html">Latest' in mid and '<option value="2026-12-02" selected>' in mid
