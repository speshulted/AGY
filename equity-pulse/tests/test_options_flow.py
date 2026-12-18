"""Hermetic tests for options chain/flow ingestion, screener integration, and HTML rendering."""

from __future__ import annotations

import datetime as dt

import pandas as pd

from src.config import load_universe_config
from src.ingest.options_flow import (
    build_options_playbook,
    select_target_expirations,
    summarize_options_chains,
)
from src.render_html import render_report_html
from src.screener.bucket_breakouts import score_bucket_1
from src.screener.bucket_fundamentals import score_bucket_3
from src.screener.bucket_swings import score_bucket_2


def _make_chain(calls: list[dict], puts: list[dict]) -> tuple[pd.DataFrame, pd.DataFrame]:
    return pd.DataFrame(calls), pd.DataFrame(puts)


def test_select_target_expirations_prefers_5_to_60_dte() -> None:
    # Local change (2026-12-03): the second pick is the nearest expiry 30+ days out, so 2-8 week ideas get an
    # option that can outlast them (Ted's version took the next weekly, 2026-12-18).
    as_of = dt.date(2026, 12, 1)
    exps = ["2026-12-02", "2026-12-11", "2026-12-18", "2027-01-15", "2027-06-18"]
    chosen = select_target_expirations(exps, as_of=as_of, max_expirations=2)
    assert chosen == ["2026-12-11", "2027-01-15"]


def test_summarize_options_chains_bullish_and_bearish_flow() -> None:
    as_of = dt.date(2026, 12, 1)

    # Bullish liquid call flow: Call vol 2200 vs OI 900 (2.44x), Put vol 500, tight spreads
    calls_df, puts_df = _make_chain(
        calls=[
            {"strike": 100.0, "lastPrice": 3.5, "bid": 3.45, "ask": 3.55, "volume": 1500, "openInterest": 500, "impliedVolatility": 0.42},
            {"strike": 108.0, "lastPrice": 1.2, "bid": 1.15, "ask": 1.25, "volume": 700, "openInterest": 400, "impliedVolatility": 0.38},
        ],
        puts=[
            {"strike": 100.0, "lastPrice": 3.2, "bid": 3.15, "ask": 3.25, "volume": 300, "openInterest": 600, "impliedVolatility": 0.44},
            {"strike": 92.0, "lastPrice": 1.1, "bid": 1.05, "ask": 1.15, "volume": 200, "openInterest": 500, "impliedVolatility": 0.48},
        ],
    )
    bull = summarize_options_chains(100.0, as_of, [("2026-12-18", calls_df, puts_df)])
    assert bull.has_options is True
    assert bull.options_liquid is True
    assert bull.unusual_call_flow is True
    assert bull.unusual_put_flow is False
    assert bull.flow_bias == "BULLISH"
    assert bull.put_call_volume_ratio is not None and bull.put_call_volume_ratio < 0.3
    assert bull.iv_skew is not None and bull.iv_skew > 0  # OTM put IV > OTM call IV
    assert len(bull.top_unusual_contracts) >= 1
    assert bull.top_unusual_contracts[0]["type"] == "CALL"

    # Bearish thin put flow: wide ATM bid-ask spreads (> 10%)
    calls_b, puts_b = _make_chain(
        calls=[
            {"strike": 50.0, "lastPrice": 2.0, "bid": 1.70, "ask": 2.30, "volume": 300, "openInterest": 800, "impliedVolatility": 0.55},
        ],
        puts=[
            {"strike": 50.0, "lastPrice": 2.4, "bid": 2.10, "ask": 2.70, "volume": 1600, "openInterest": 700, "impliedVolatility": 0.60},
        ],
    )
    bear = summarize_options_chains(50.0, as_of, [("2026-12-18", calls_b, puts_b)])
    assert bear.has_options is True
    assert bear.options_liquid is False  # avg spread > 10%
    assert bear.unusual_put_flow is True
    assert bear.flow_bias == "BEARISH"


def test_screeners_integrate_options_flow_and_html_renders_strip() -> None:
    cfg = load_universe_config()
    bull_opt = {
        "has_options": True,
        "options_liquid": True,
        "unusual_call_flow": True,
        "unusual_put_flow": False,
        "flow_bias": "BULLISH",
        "put_call_volume_ratio": 0.35,
        "call_vol_to_oi": 2.4,
        "put_vol_to_oi": 0.5,
        "total_call_volume": 2400,
        "total_put_volume": 840,
        "atm_iv": 0.45,
        "avg_atm_spread_pct": 0.03,
        "top_unusual_contracts": [
            {"type": "CALL", "expiry": "2026-12-18", "strike": 26.0, "volume": 1400, "open_interest": 400, "vol_oi_ratio": 3.5}
        ],
    }
    rec = {
        "ticker": "OPTN",
        "market": {
            "close": 25.0,
            "prev_close": 23.0,
            "gap_pct": 0.05,
            "sma20": 23.5,
            "ema20": 24.0,
            "sma50": 21.0,
            "sma200": 18.0,
            "high_20d": 24.5,
            "low_20d": 20.0,
            "high_55d": 24.8,
            "low_50d": 19.0,
            "low_52w": 21.0,
            "atr14": 1.1,
            "atr_extension": 1.3,
            "rvol_20d": 2.4,
            "avg_dollar_vol_20d": 15_000_000.0,
            "market_cap": 900_000_000.0,
            "enterprise_value": 900_000_000.0,
            "float_shares": 30_000_000.0,
            "exchange": "NASDAQ",
            "quote_type": "EQUITY",
            "prev_close_below_ema20": False,
            "has_lower_high_under_sma50": False,
            "stabilizing_rs": True,
        },
        "sec": {
            "has_sec_filings": True,
            "has_recent_24h_filing": False,
            "eight_k_events": [{"filing_date": "2026-12-01", "items": ["1.01"], "sentiment": "POSITIVE"}],
            "form4_transactions": [],
            "dilution": {"has_active_shelf_90d": False, "recent_forms": []},
            "fundamentals": {"accrual_ratio": 0.14},
            "sec_urls": ["https://www.sec.gov/example"],
        },
        "short_interest": {"latest_short_vol_ratio": 0.35, "rising_short_trend": False, "ftd_spike": False},
        "earnings": {"days_to_earnings": 25, "eps_revision_direction": "UP"},
        "options_flow": bull_opt,
    }

    # Bucket 1 LONG gets score boost + unusual call flow driver
    b1_with = score_bucket_1(rec, cfg)
    rec_no_opt = dict(rec, options_flow={})
    b1_without = score_bucket_1(rec_no_opt, cfg)
    assert len(b1_with) == 1
    assert b1_with[0]["score"] > b1_without[0]["score"]
    assert any("Unusual bullish call flow" in r for r in b1_with[0]["reasons"])

    # Bucket 2 LONG triggers standalone on liquid unusual bullish options flow (no insider cluster needed)
    b2 = score_bucket_2(rec, cfg)
    assert len(b2) == 1 and b2[0]["direction"] == "LONG"
    assert any("Unusual bullish options flow" in r for r in b2[0]["reasons"])

    # Bucket 3 SHORT gets bullish call flow squeeze warning
    b3 = score_bucket_3(rec, cfg)
    assert len(b3) == 1 and b3[0]["direction"] == "SHORT"
    assert any("BULLISH CALL FLOW SQUEEZE RISK" in w for w in b3[0]["warnings"])

    # HTML dashboard renders Options Flow & Chain strip
    report_md = (
        "# Equity Pulse Daily Research Brief — 2026-12-01\n\n"
        "### [LONG] OPTN — Bucket 1 (1-5d)\n"
        "- **Plain-English Takeaway**: Test.\n"
        f"- **Ref Price**: ${b1_with[0]['ref_price']:.2f} | **RVOL**: 2.40x\n"
        f"- **Entry Zone**: ${b1_with[0]['entry_low']:.2f} - ${b1_with[0]['entry_high']:.2f} | "
        f"**Stop Price**: ${b1_with[0]['stop_price']:.2f} | **Target Price**: ${b1_with[0]['target_price']:.2f}\n"
        "- **How this fails (Invalidation)**: Break below stop.\n"
    )
    payload = {"run_date": "2026-12-01", "buckets": {"bucket_1": b1_with, "bucket_2": [], "bucket_3": []}}
    html_out = render_report_html(report_md, payload)
    assert "Options Flow &amp; Chain" in html_out
    assert "BULLISH · Liquid" in html_out
    assert "Top unusual: CALL $26.0" in html_out
    assert "How to Lay This Call Trade (Educational Blueprint)" in html_out


def test_build_options_playbook_selects_real_listed_strikes_for_calls_and_puts() -> None:
    as_of = dt.date(2026, 12, 1)
    calls_df, puts_df = _make_chain(
        calls=[
            {"strike": 100.0, "lastPrice": 4.0, "bid": 3.9, "ask": 4.1, "volume": 1200, "openInterest": 1500, "impliedVolatility": 0.40},
            {"strike": 110.0, "lastPrice": 1.2, "bid": 1.1, "ask": 1.3, "volume": 800, "openInterest": 1200, "impliedVolatility": 0.38},
        ],
        puts=[
            {"strike": 100.0, "lastPrice": 3.8, "bid": 3.7, "ask": 3.9, "volume": 900, "openInterest": 1400, "impliedVolatility": 0.42},
            {"strike": 90.0, "lastPrice": 1.0, "bid": 0.9, "ask": 1.1, "volume": 700, "openInterest": 1100, "impliedVolatility": 0.46},
        ],
    )
    summary = summarize_options_chains(100.0, as_of, [("2026-12-18", calls_df, puts_df)]).to_dict()

    long_pb = build_options_playbook("LONG", "1-5d", 100.0, 99.0, 101.0, 95.0, 111.0, summary)
    assert long_pb["available"] is True
    assert long_pb["option_type"] == "CALL"
    assert long_pb["expiry"] == "2026-12-18"
    assert long_pb["long_strike"] == 100.0
    assert long_pb["short_strike"] == 110.0
    assert long_pb["est_spread_debit_per_share"] == 2.8
    assert long_pb["est_spread_debit_usd"] == 280.0
    assert long_pb["est_spread_max_profit_usd"] == 720.0
    assert long_pb["schwab_strategy"] == "Vertical Call Spread"
    assert long_pb["schwab_entry_order_type"] == "Net Debit"
    assert long_pb["schwab_exit_order_type"] == "Net Credit"
    assert len(long_pb["steps"]) == 5
    assert 'Strategy "Vertical" (Vertical Call Spread' in long_pb["steps"][2]
    assert 'Order Type to "Net Debit"' in long_pb["steps"][3]
    assert 'Order Type "Net Credit"' in long_pb["steps"][4]

    short_pb = build_options_playbook("SHORT", "1-5d", 100.0, 99.0, 101.0, 105.0, 89.0, summary)
    assert short_pb["available"] is True
    assert short_pb["option_type"] == "PUT"
    assert short_pb["long_strike"] == 100.0
    assert short_pb["short_strike"] == 90.0
    assert short_pb["est_spread_debit_per_share"] == 2.8
    assert short_pb["est_spread_debit_usd"] == 280.0
    assert short_pb["est_spread_max_profit_usd"] == 720.0
    assert short_pb["schwab_strategy"] == "Vertical Put Spread"
    assert short_pb["schwab_entry_order_type"] == "Net Debit"
    assert short_pb["schwab_exit_order_type"] == "Net Credit"
    assert any("Bear Put Spread" in s for s in short_pb["steps"])
    assert 'Strategy "Vertical" (Vertical Put Spread' in short_pb["steps"][2]
    assert "Sell to Close the $100 Put and Buy to Close the $90 Put" in short_pb["steps"][4]

    short_md = (
        "# Equity Pulse Daily Research Brief — 2026-12-01\n\n"
        "### [SHORT] SHRT — Bucket 1 (1-5d)\n"
        "- **Plain-English Takeaway**: Test.\n"
        "- **Ref Price**: $100.00 | **RVOL**: 2.50x\n"
        "- **Entry Zone**: $99.00 - $101.00 | **Stop Price**: $105.00 | **Target Price**: $89.00\n"
        "- **Squeeze / Upside Hazard**: Squeeze risk.\n"
    )
    short_payload = {
        "run_date": "2026-12-01",
        "buckets": {
            "bucket_1": [
                {
                    "ticker": "SHRT",
                    "direction": "SHORT",
                    "bucket": 1,
                    "ref_price": 100.0,
                    "entry_low": 99.0,
                    "entry_high": 101.0,
                    "stop_price": 105.0,
                    "target_price": 89.0,
                    "reward_risk_ratio": 2.2,
                    "options_flow": summary,
                    "options_playbook": short_pb,
                }
            ],
            "bucket_2": [],
            "bucket_3": [],
        },
    }
    short_html = render_report_html(short_md, short_payload)
    assert "Schwab: Vertical Put Spread (1-Order Net Debit)" in short_html


def test_build_options_playbook_single_leg_only_omits_vertical_spread() -> None:
    as_of = dt.date(2026, 12, 1)
    calls_df, puts_df = _make_chain(
        calls=[
            {"strike": 20.0, "lastPrice": 0.25, "bid": 0.20, "ask": 0.30, "volume": 10, "openInterest": 15, "impliedVolatility": 0.35},
        ],
        puts=[],
    )
    summary = summarize_options_chains(19.82, as_of, [("2026-12-18", calls_df, puts_df)]).to_dict()
    pb = build_options_playbook("LONG", "1-5d", 19.82, 19.62, 20.02, 18.66, 22.48, summary)
    assert pb["available"] is True
    assert pb["long_strike"] == 20.0
    assert pb["short_strike"] is None
    assert pb["schwab_strategy"] == "Single Call"
    assert pb["schwab_entry_order_type"] == "Limit"
    assert pb["schwab_exit_order_type"] == "Limit"
    assert all("Net Debit" not in s for s in pb["steps"])
    assert all("Net Credit" not in s for s in pb["steps"])


