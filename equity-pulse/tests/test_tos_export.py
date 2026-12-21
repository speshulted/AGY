"""Hermetic unit tests for thinkorswim Watchlist CSV and thinkScript Chart Levels exports."""

from __future__ import annotations

import json
from pathlib import Path

from src.cli import main as cli_main
from src.config import load_universe_config
from src.render_html import write_report_dashboard
from src.tos_export import (
    extract_tos_data,
    render_thinkscript,
    render_tos_watchlist_csv,
    write_tos_exports,
)

SAMPLE_REPORT = """# Equity Pulse Daily Research Brief — 2026-12-18

## Plain-English Summary
- **Market Mood**: Steady tape with rotation into semis and industrial ETFs.

## Investing Recommendations (Long)

### [LONG] NVDA — Bucket 2 (2-8w)
- **Plain-English Takeaway**: Breakout on strong relative volume.
- **Ref Price**: $140.00 | **RVOL**: 2.10x | **Market Cap**: $3,400,000,000,000
- **Entry Zone**: $138.00 - $142.00 | **Stop Price**: $130.00 | **Target Price**: $165.00 (R:R 2.50)
- **Conviction**: 4/5 — Strong institutional flow.
- **How this fails (Invalidation)**: Close below $130.00.

### [LONG] XLI — Bucket 4 (2-8w)
- **Plain-English Takeaway**: Industrial ETF leadership above 50-day average.
- **Ref Price**: $135.00 | **RVOL**: 1.45x | **Market Cap**: N/A (ETF)
- **Entry Zone**: $134.00 - $136.00 | **Stop Price**: $129.00 | **Target Price**: $150.00 (R:R 2.50)
- **Conviction**: 3/5 — Broad sector participation.
- **How this fails (Invalidation)**: Break below $129.00.

### [LONG] GOOG — Bucket 3 (1-6m+)
- **Plain-English Takeaway**: Should never survive do_not_trade enforcement.
- **Ref Price**: $190.00 | **RVOL**: 1.20x | **Market Cap**: $2,300,000,000,000
- **Entry Zone**: $188.00 - $192.00 | **Stop Price**: $180.00 | **Target Price**: $215.00 (R:R 2.50)
- **How this fails (Invalidation)**: Close below $180.00.

### [LONG] FAKE — Bucket 1 (1-5d)
- **Plain-English Takeaway**: Fabricated ticker absent from candidates JSON.
- **Ref Price**: $50.00 | **RVOL**: 3.00x | **Market Cap**: $500,000,000
- **Entry Zone**: $49.00 - $51.00 | **Stop Price**: $45.00 | **Target Price**: $62.00 (R:R 2.40)
- **How this fails (Invalidation)**: Close below $45.00.

## Short Recommendations

### [SHORT] ZOMB — Bucket 3 (1-6m+)
- **Plain-English Takeaway**: Cash burn and active shelf dilution.
- **Ref Price**: $20.00 | **RVOL**: 1.90x | **Market Cap**: $300,000,000
- **Entry Zone**: $19.50 - $20.50 | **Stop Price**: $22.00 | **Target Price**: $15.00 (R:R 2.50)
- **Conviction**: 4/5 — Severe accrual divergence.
- **Squeeze / Upside Hazard**: High short interest near $22.00.

### [SHORT] BADP — Bucket 1 (1-5d)
- **Plain-English Takeaway**: Missing mandatory counter-thesis so validation fails.
- **Ref Price**: $30.00 | **RVOL**: 2.20x | **Market Cap**: $400,000,000
- **Entry Zone**: $29.50 - $30.50 | **Stop Price**: $32.00 | **Target Price**: $25.00 (R:R 2.50)

## Rejected / Filtered Candidates
- SKIP (Bucket 1): Rejected by risk critic.
"""

SAMPLE_CANDIDATES = {
    "run_date": "2026-12-18",
    "macro": {"choppy_regime": False},
    "buckets": {
        "bucket_1": [
            {
                "ticker": "BADP",
                "direction": "SHORT",
                "bucket": 1,
                "horizon": "1-5d",
                "ref_price": 30.0,
                "entry_low": 29.5,
                "entry_high": 30.5,
                "stop_price": 32.0,
                "target_price": 25.0,
                "rvol_20d": 2.2,
                "market_cap": 400_000_000,
                "score": 80.0,
            }
        ],
        "bucket_2": [
            {
                "ticker": "NVDA",
                "direction": "LONG",
                "bucket": 2,
                "horizon": "2-8w",
                "ref_price": 140.0,
                "entry_low": 138.0,
                "entry_high": 142.0,
                "stop_price": 130.0,
                "target_price": 165.0,
                "rvol_20d": 2.1,
                "market_cap": 3_400_000_000_000,
                "score": 88.0,
            }
        ],
        "bucket_3": [
            {
                "ticker": "ZOMB",
                "direction": "SHORT",
                "bucket": 3,
                "horizon": "1-6m+",
                "ref_price": 20.0,
                "entry_low": 19.5,
                "entry_high": 20.5,
                "stop_price": 22.0,
                "target_price": 15.0,
                "rvol_20d": 1.9,
                "market_cap": 300_000_000,
                "score": 91.0,
            }
        ],
        "bucket_4": [
            {
                "ticker": "XLI",
                "direction": "LONG",
                "bucket": 4,
                "horizon": "2-8w",
                "ref_price": 135.0,
                "entry_low": 134.0,
                "entry_high": 136.0,
                "stop_price": 129.0,
                "target_price": 150.0,
                "rvol_20d": 1.45,
                "market_cap": None,
                "score": 79.0,
            }
        ],
    },
}

SAMPLE_PORTFOLIO = {
    "core_positions": [
        {
            "symbol": "GOOG",
            "avg_cost": 172.50,
            "live_price": 191.20,
            "live_gain_pct": 10.84,
            "preliminary_action": "TAKE_PARTIAL_PROFIT",
            "technicals": {"support_level": 181.00, "resistance_level": 198.50},
        },
        {
            "symbol": "NVDA",
            "avg_cost": 110.00,
            "live_price": 140.00,
            "live_gain_pct": 27.27,
            "preliminary_action": "HOLD_WATCH",
            "technicals": {"support_level": 128.00, "resistance_level": 148.00},
        },
        {
            "symbol": "SQQQ",
            "avg_cost": 18.00,
            "live_price": 12.00,
            "live_gain_pct": -33.33,
            "preliminary_action": "UNWIND_HEDGE",
            "technicals": {"support_level": 11.20, "resistance_level": 14.50},
        },
        {
            "symbol": "OLDQ",
            "delisted_or_corp_action": True,
            "avg_cost": 10.00,
            "technicals": {},
        },
        {
            "symbol": "NVDA 01/15/2027 150.00 C",
            "is_option": True,
            "avg_cost": 12.00,
            "technicals": {},
        },
    ]
}


def test_extract_and_render_setups_and_portfolio_respects_rules() -> None:
    cfg = load_universe_config()
    data = extract_tos_data(SAMPLE_REPORT, SAMPLE_CANDIDATES, SAMPLE_PORTFOLIO, cfg=cfg)

    assert data["run_date"] == "2026-12-18"
    setup_syms = [s["ticker"] for s in data["setups"]]
    # NVDA (B2), XLI (B4 ETF), and ZOMB (B3 Short) survive; GOOG, FAKE, BADP, SKIP are excluded
    assert setup_syms == ["NVDA", "XLI", "ZOMB"]
    # Portfolio holdings include GOOG, NVDA, SQQQ; skip delisted OLDQ and option row
    assert [h["ticker"] for h in data["holdings"]] == ["GOOG", "NVDA", "SQQQ"]
    # Watchlist puts setups first, then remaining unique holdings (NVDA not duplicated)
    assert data["watchlist"] == ["NVDA", "XLI", "ZOMB", "GOOG", "SQQQ"]

    csv_text = render_tos_watchlist_csv(data)
    assert csv_text == "NVDA\nXLI\nZOMB\nGOOG\nSQQQ\n"
    assert "Symbol" not in csv_text and "LONG" not in csv_text

    ts_text = render_thinkscript(data)
    assert "declare upper;" in ts_text
    assert 'GetSymbol() == "NVDA" then 142.00' in ts_text
    assert 'GetSymbol() == "XLI" then 150.00' in ts_text
    assert 'GetSymbol() == "ZOMB" then 22.00' in ts_text
    # GOOG appears ONLY in portfolio lines/labels, never as a setup card
    assert 'EP 2026-12-18 [LONG B3' not in ts_text
    assert 'EP PORTFOLIO 2026-12-18 | TAKE PARTIAL PROFIT | Avg $172.50 (+10.8%)' in ts_text
    assert 'GetSymbol() == "SQQQ" then 18.00' in ts_text
    # NVDA is already a setup card so it is not duplicated in Port_AvgCost
    assert 'GetSymbol() == "NVDA" then 110.00' not in ts_text
    assert "AddCloud(" in ts_text
    assert "OLDQ" not in ts_text


def test_extract_markdown_only_without_candidates_still_enforces_do_not_trade() -> None:
    cfg = load_universe_config()
    data = extract_tos_data(SAMPLE_REPORT, None, None, cfg=cfg)
    syms = [s["ticker"] for s in data["setups"]]
    assert "GOOG" not in syms
    assert "NVDA" in syms and "XLI" in syms and "ZOMB" in syms


def test_empty_day_renders_valid_thinkscript_and_empty_watchlist() -> None:
    data = extract_tos_data("# Equity Pulse Daily Research Brief — 2026-12-18\nNo setups today.\n", {"run_date": "2026-12-18", "buckets": {}}, None)
    assert data["watchlist"] == []
    assert render_tos_watchlist_csv(data) == ""
    ts_text = render_thinkscript(data)
    assert "declare upper;" in ts_text
    assert "plot EP_EntryHigh = Double.NaN;" in ts_text
    assert "plot Port_AvgCost    = if showPortfolioLevels then (Double.NaN) else Double.NaN;" in ts_text
    assert "else if" not in ts_text


def test_write_tos_exports_cli_and_html_dashboard_links(tmp_path: Path, capsys) -> None:
    rep = tmp_path / "2026-12-18.md"
    cand = tmp_path / "candidates_2026-12-18.json"
    port = tmp_path / "portfolio_2026-12-18.json"
    rep.write_text(SAMPLE_REPORT, encoding="utf-8")
    cand.write_text(json.dumps(SAMPLE_CANDIDATES), encoding="utf-8")
    port.write_text(json.dumps(SAMPLE_PORTFOLIO), encoding="utf-8")

    # Before ToS exports exist, HTML omits thinkorswim links
    html_before, _ = write_report_dashboard(rep, cand, output_dir=tmp_path, portfolio_path=port)
    before_text = html_before.read_text(encoding="utf-8")
    assert "tos_watchlist_2026-12-18.csv" not in before_text
    assert "blocklist" not in before_text.lower()

    # Run CLI export-tos end-to-end
    rc = cli_main([
        "export-tos",
        "--report", str(rep),
        "--candidates", str(cand),
        "--portfolio", str(port),
        "--output-dir", str(tmp_path),
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["run_date"] == "2026-12-18"
    assert out["setups_count"] == 3
    assert out["watchlist_count"] == 5

    for fname in (
        "tos_watchlist_2026-12-18.csv",
        "tos_watchlist_latest.csv",
        "tos_levels_2026-12-18.ts",
        "tos_levels_latest.ts",
    ):
        assert (tmp_path / fname).exists(), fname

    # After ToS exports exist, HTML dashboard shows both download chips
    html_after, _ = write_report_dashboard(rep, cand, output_dir=tmp_path, portfolio_path=port)
    after_text = html_after.read_text(encoding="utf-8")
    assert 'href="tos_watchlist_2026-12-18.csv" download' in after_text
    assert 'href="tos_levels_2026-12-18.ts" download' in after_text
    assert "blocklist" not in after_text.lower()


def test_write_tos_exports_direct_helper(tmp_path: Path) -> None:
    rep = tmp_path / "2026-12-18.md"
    rep.write_text("# Equity Pulse Daily Research Brief — 2026-12-18\n", encoding="utf-8")
    res = write_tos_exports(rep, output_dir=tmp_path)
    assert res["setups_count"] == 0
    assert Path(res["watchlist_latest_path"]).exists()
    assert Path(res["thinkscript_latest_path"]).exists()
