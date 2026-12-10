"""Fixes made while porting Ted's 2026-12-02 options update (research/2026-12-03-ours-vs-ted-outputs.md)."""

from __future__ import annotations

import datetime as dt

import pandas as pd

from src.cli import _render_card_lines
from src.config import load_universe_config
from src.ingest.options_flow import OptionsFlowSummary, build_options_playbook, summarize_options_chains
from src.render_html import render_report_html
from src.screener.bucket_swings import score_bucket_2

AS_OF = dt.date(2026, 12, 3)


def _premarket_chain() -> list[tuple[str, pd.DataFrame, pd.DataFrame]]:
    """A chain as Yahoo serves it before the open: no bids, placeholder IVs of a few percent."""
    calls = pd.DataFrame([
        {"strike": 52.5, "lastPrice": 3.1, "bid": 0.0, "ask": 0.0, "volume": 900, "openInterest": 400, "impliedVolatility": 0.034},
        {"strike": 55.0, "lastPrice": 2.0, "bid": 0.0, "ask": 0.0, "volume": 600, "openInterest": 300, "impliedVolatility": 0.031},
    ])
    puts = pd.DataFrame([
        {"strike": 52.5, "lastPrice": 2.2, "bid": 0.0, "ask": 0.0, "volume": 100, "openInterest": 500, "impliedVolatility": 0.036},
    ])
    return [("2026-12-11", calls, puts)]


def test_placeholder_iv_without_live_bid_reads_as_unavailable() -> None:
    s = summarize_options_chains(53.71, AS_OF, _premarket_chain())
    assert s.has_options is True
    assert s.atm_iv is None  # Ted's 1%-500% filter would have reported 3.4%
    assert s.quotes_available is False
    assert s.avg_atm_spread_pct is None


def test_implausibly_low_iv_is_dropped_even_with_a_bid() -> None:
    calls = pd.DataFrame([{"strike": 100.0, "lastPrice": 3.0, "bid": 2.9, "ask": 3.1, "volume": 10, "openInterest": 10, "impliedVolatility": 0.02}])
    s = summarize_options_chains(100.0, AS_OF, [("2026-12-18", calls, pd.DataFrame())])
    assert s.atm_iv is None
    calls.loc[0, "impliedVolatility"] = 0.45
    assert summarize_options_chains(100.0, AS_OF, [("2026-12-18", calls, pd.DataFrame())]).atm_iv == 0.45


def test_no_quotes_card_says_so_instead_of_thin() -> None:
    opt = summarize_options_chains(53.71, AS_OF, _premarket_chain()).to_dict()
    pb = build_options_playbook("LONG", "1-5d", 53.71, 53.17, 54.25, 50.05, 61.77, opt)
    assert "not being quoted" in pb["liquidity_note"]
    assert "thinly traded" not in pb["liquidity_note"]
    assert any("(8 days away)" in s for s in pb["steps"])


def test_short_dated_expiry_is_called_out_for_a_swing_idea() -> None:
    opt = summarize_options_chains(53.71, AS_OF, _premarket_chain()).to_dict()
    pb = build_options_playbook("LONG", "2-8w", 53.71, 53.17, 54.25, 50.05, 61.77, opt)
    step = next(s for s in pb["steps"] if s.startswith("2."))
    assert "2–6 weeks" not in step and "can end before this idea has fully played out" in step


def test_no_options_blueprint_matches_card_direction() -> None:
    empty = OptionsFlowSummary().to_dict()
    long_pb = build_options_playbook("LONG", "1-5d", 23.83, 23.59, 24.07, 22.37, 27.03, empty)
    short_pb = build_options_playbook("SHORT", "1-5d", 23.83, 23.59, 24.07, 25.29, 20.63, empty)
    long_text, short_text = " ".join(long_pb["steps"]), " ".join(short_pb["steps"])
    assert "Buy or short" not in long_text and "Buy stock shares" in long_text and "Short" not in long_text
    assert "Short the stock" in short_text and "Buy stock shares" not in short_text


def _card(opt: dict, pb: dict) -> dict:
    return {
        "ticker": "SI", "direction": "LONG", "bucket": 1, "horizon": "1-5d", "score": 80.0, "market_cap": 900_000_000.0,
        "ref_price": 23.83, "entry_low": 23.59, "entry_high": 24.07, "stop_price": 22.37, "target_price": 27.03,
        "reward_risk_ratio": 2.19, "rvol_20d": 2.1, "reasons": ["Breakout"], "warnings": [],
        "options_flow": opt, "options_playbook": pb, "sec_urls": [],
    }


def test_no_listed_options_renders_plain_words_never_raw_fields() -> None:
    opt = OptionsFlowSummary().to_dict()
    c = _card(opt, build_options_playbook("LONG", "1-5d", 23.83, 23.59, 24.07, 22.37, 27.03, opt))
    md = (
        "# Equity Pulse Daily Research Brief — 2026-12-03\n\n"
        "### [LONG] SI — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: Test.\n"
        "- **Ref Price**: $23.83 | **RVOL**: 2.10x\n"
        "- **Entry Zone**: $23.59 - $24.07 | **Stop Price**: $22.37 | **Target Price**: $27.03\n"
        "- **Options Flow & Chain**: `has_options: false` | Bias `NONE`\n"
        "- **How this fails (Invalidation)**: Break below stop.\n"
    )
    html_out = render_report_html(md, {"run_date": "2026-12-03", "buckets": {"bucket_1": [c], "bucket_2": [], "bucket_3": []}})
    assert "No listed options for this stock." in html_out
    assert "has_options" not in html_out and "`" not in html_out.split("<body")[1]
    assert "How to Lay This Stock Trade" in html_out and "How to Lay This Call Trade" not in html_out

    lines = "\n".join(_render_card_lines(c, 1))
    assert "No listed options for this stock." in lines and "`" not in lines


def test_multi_line_bullets_render_whole_with_links_and_no_markdown() -> None:
    # Live test run 2026-12-03: web-reading write-ups use sub-bullets; the page showed only the first, as raw markdown.
    opt = OptionsFlowSummary().to_dict()
    c = _card(opt, {})
    md = (
        "### [LONG] SI — Bucket 1 (1-5d)\n"
        "- **Plain-English Takeaway**: It rose on news. What could go wrong:\n"
        "  - It may give back the jump.\n"
        "- **Ref Price**: $23.83 | **RVOL**: 2.10x\n"
        "- **Entry Zone**: $23.59 - $24.07 | **Stop Price**: $22.37 | **Target Price**: $27.03\n"
        "- **Deterministic Drivers**:\n  - Volume was 2.1 times usual.\n  - New one-month high.\n"
        "- **Catalyst Check**:\n"
        "  - **Guidance**: raised, per [the 2026-12-02 release](https://example.com/pr?a=1&b=2).\n"
        "- **How this fails (Invalidation)**:\n  - A close below $22.37.\n"
    )
    html_out = render_report_html(md, {"run_date": "2026-12-03", "buckets": {"bucket_1": [c], "bucket_2": [], "bucket_3": []}})
    body = html_out.split("<article", 1)[1]
    assert "It may give back the jump." in body and "New one-month high." in body and "A close below $22.37." in body
    assert '<a href="https://example.com/pr?a=1&amp;b=2"' in body and ">the 2026-12-02 release</a>" in body
    assert "**" not in body and "](http" not in body and "- Volume" not in body


def test_failed_fetch_blueprint_says_data_not_loaded_not_that_no_options_exist() -> None:
    # Audit 2026-12-03 finding: a failed fetch read "Stock shares only (no listed options)" in the blueprint.
    opt = OptionsFlowSummary(source="fetch_failed").to_dict()
    pb = build_options_playbook("LONG", "1-5d", 23.83, 23.59, 24.07, 22.37, 27.03, opt)
    assert "could not be loaded" in pb["recommended_vehicle"] and "no listed options" not in pb["recommended_vehicle"].lower()
    c = _card(opt, pb)
    md = (
        "### [LONG] SI — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: Test.\n"
        "- **Ref Price**: $23.83 | **RVOL**: 2.10x\n"
        "- **Entry Zone**: $23.59 - $24.07 | **Stop Price**: $22.37 | **Target Price**: $27.03\n"
        "- **How this fails (Invalidation)**: Break below stop.\n"
    )
    html_out = render_report_html(md, {"run_date": "2026-12-03", "buckets": {"bucket_1": [c], "bucket_2": [], "bucket_3": []}})
    body = html_out.split("<article", 1)[1]
    assert "could not be loaded" in body and "no listed options" not in body.lower()
    lines = "\n".join(_render_card_lines(c, 1))
    assert "no listed options" not in lines.lower()


def test_same_ticker_in_two_buckets_gets_its_own_buckets_blueprint() -> None:
    # Audit 2026-12-03: the lookup was keyed by (ticker, side), so bucket 1's card got bucket 3's blueprint.
    opt = summarize_options_chains(53.71, AS_OF, _premarket_chain()).to_dict()
    b1 = dict(_card(opt, build_options_playbook("LONG", "1-5d", 23.83, 23.59, 24.07, 22.37, 27.03, opt)), bucket=1)
    b3 = dict(_card(opt, {"available": True, "steps": ["1. BUCKET-THREE STEP"], "recommended_vehicle": "B3 VEHICLE",
                          "long_strike": 30.0, "expiry": "2027-06-18"}), bucket=3, horizon="1-6m+")
    md = ""
    for b, h in ((1, "1-5d"), (3, "1-6m+")):
        md += (
            f"### [LONG] SI — Bucket {b} ({h})\n- **Plain-English Takeaway**: Test.\n"
            "- **Ref Price**: $23.83 | **RVOL**: 2.10x\n"
            "- **Entry Zone**: $23.59 - $24.07 | **Stop Price**: $22.37 | **Target Price**: $27.03\n"
            "- **How this fails (Invalidation)**: Break below stop.\n\n"
        )
    html_out = render_report_html(md, {"run_date": "2026-12-03", "buckets": {"bucket_1": [b1], "bucket_2": [], "bucket_3": [b3]}})
    first, second = html_out.split("<article")[1:3]
    assert "BUCKET-THREE STEP" not in first and "2026-12-11" in first
    assert "BUCKET-THREE STEP" in second and "Exp 2027-06-18" in second


def test_failed_options_fetch_says_data_unavailable() -> None:
    opt = OptionsFlowSummary(source="fetch_failed").to_dict()
    lines = "\n".join(_render_card_lines(_card(opt, {}), 1))
    assert "could not be loaded today" in lines


def test_swing_short_with_no_call_volume_does_not_crash() -> None:
    cfg = load_universe_config()
    rec = {
        "ticker": "PUTZ",
        "market": {"close": 20.0, "sma50": 24.0, "ema20": 22.0, "has_lower_high_under_sma50": True, "atr14": 1.0,
                   "rvol_20d": 1.5, "market_cap": 900_000_000.0, "float_shares": 40_000_000.0,
                   "avg_dollar_vol_20d": 20_000_000.0},
        "sec": {"form4_transactions": [], "sec_urls": []},
        "short_interest": {},
        "earnings": {"eps_revision_direction": "DOWN"},
        "options_flow": {"has_options": True, "options_liquid": True, "unusual_put_flow": True,
                         "put_call_volume_ratio": None, "put_vol_to_oi": 2.0, "atm_iv": 0.6},
    }
    out = score_bucket_2(rec, cfg)
    assert any("P/C vol N/A" in r for c in out for r in c["reasons"])
