"""Hermetic tests for portfolio CSV parsing, conflict/decay/tax diagnostics, validation, and HTML rendering."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from src import cli
from src.config import load_universe_config
from src.notify.push import format_mobile_digest
from src.portfolio import (
    build_portfolio_analysis,
    parse_positions_csv,
    render_deterministic_portfolio_markdown,
)
from src.render_html import render_report_html, write_report_dashboard
from src.validate import insert_section, validate_report_text

SAMPLE_CSV = """"Positions for account Stonks ...351 as of 09:58 AM ET, 2026/12/15"

"Symbol","Description","Qty (Quantity)","Price","Price Chng $ (Price Change $)","Price Chng % (Price Change %)","Mkt Val (Market Value)","Day Chng $ (Day Change $)","Day Chng % (Day Change %)","Cost Basis","Gain % (Gain/Loss %)","Gain $ (Gain/Loss $)","Ratings","Reinvest?","Reinvest Capital Gains?","% of Acct (% of Account)","Asset Type",
"090911702","BIOLASE INC XXXBANKRUPTCY EFF: 11/09/26","30","0.00","N/A","N/A","$0.00","N/A","N/A","$523.61","-100%","-$523.61","-","N/A","N/A","N/A","Equity",
"NO NUMBER","SIREN NASDAQ NEXGEN XXXPOSSIBLE FUTURE PAYMENTSEFF: 08/04/26","1.2897","N/A","N/A","N/A","N/A","N/A","N/A","$57.06","N/A","N/A","-","N/A","N/A","N/A","ETFs & Closed End Funds",
"GOOG","ALPHABET INC CLASS C","497.2","264.17","1.13","0.43%","$131,345.32","$561.84","0.43%","$143,778.18","-8.65%","-$12,432.86","C","No","N/A","36.81%","Equity",
"NVDA","NVIDIA CORP","322.1305","122.34","-1.28","-1.04%","$39,409.45","-$412.33","-1.04%","$56,769.34","-30.58%","-$17,359.89","B","No","N/A","11.05%","Equity",
"NVD","GRANITESHARES 2X SHORT NVDA DAILY ETF","2,533.248","6.675","0.135","2.06%","$16,909.43","$341.99","2.06%","$21,203.90","-20.25%","-$4,294.47","--","No","N/A","4.74%","ETFs & Closed End Funds",
"UVIX","2X LONG VIX FUTURES ETF","224.6467","46.51","-0.75","-1.59%","$10,448.32","-$168.49","-1.59%","$36,520.27","-71.39%","-$26,071.95","--","No","N/A","2.93%","ETFs & Closed End Funds",
"DLTR","DOLLAR TREE INC","220","145.73","-0.20","-0.14%","$32,060.60","-$44.00","-0.14%","$24,133.69","32.85%","$7,926.91","C","No","N/A","8.99%","Equity",
"ET","ENERGY TRANSFER L P LP","201","18.755","0.025","0.13%","$3,769.76","$5.03","0.13%","$3,973.04","-5.12%","-$203.28","-","No","N/A","1.06%","Equity",
"ULTY","YIELDMAX ULTRA OPTION INCOME STRATEGY ETF","30","18.50","0.09","0.49%","$555.00","$2.70","0.49%","$1,444.51","-61.58%","-$889.51","--","No","N/A","0.16%","ETFs & Closed End Funds",
"MSFT","MICROSOFT CORP","1.0198","432.915","4.725","1.1%","$441.49","$4.82","1.1%","$394.51","11.91%","$46.98","A","Yes","N/A","0.12%","Equity",
"Cash & Cash Investments","--","--","--","--","--","$5,331.05","$2,275.45","74.47%","--","--","--","--","--","--","1.49%","Cash and Money Market",
"Positions Total","","--","--","--","--","$240,270.42","$0.00","0.0%","$288,797.11","-16.8%","-$48,526.69","--","--","--","--","--",
"""


def _write_csv(tmp_path: Path) -> Path:
    p = tmp_path / "positions.csv"
    p.write_text(SAMPLE_CSV, encoding="utf-8")
    return p


def test_parse_positions_csv_classifies_holdings(tmp_path: Path) -> None:
    parsed = parse_positions_csv(_write_csv(tmp_path), cfg=load_universe_config())
    assert "Stonks" in parsed["account_label"]
    assert parsed["cash_usd"] == pytest.approx(5331.05)
    by_sym = {h["symbol"]: h for h in parsed["holdings"]}
    assert by_sym["090911702"]["delisted_or_corp_action"] is True
    assert by_sym["NO NUMBER"]["delisted_or_corp_action"] is True
    assert by_sym["GOOG"]["in_screen_do_not_trade"] is True
    assert by_sym["GOOG"]["optionable_lot_contracts"] == 4
    assert by_sym["ET"]["is_mlp"] is True
    assert by_sym["NVD"]["leveraged_or_decaying"] is True
    assert by_sym["UVIX"]["leveraged_or_decaying"] is True
    assert by_sym["ULTY"]["leveraged_or_decaying"] is True


def test_portfolio_analysis_detects_conflicts_decay_tax_and_overlap(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path)
    cache_records = {
        "DLTR": {
            "market": {
                "as_of": "2026-12-15", "close": 150.0, "sma50": 135.0, "sma200": 120.0,
                "high_20d": 152.0, "low_20d": 140.0, "high_52w": 155.0, "low_52w": 90.0, "atr14": 3.5,
            }
        }
    }
    candidates = {
        "buckets": {
            "bucket_1": [{"ticker": "DLTR", "bucket": 1, "direction": "LONG", "score": 88.5, "ref_price": 150.0,
                          "stop_price": 142.0, "target_price": 168.0}],
            "bucket_2": [], "bucket_3": [],
        }
    }
    out = build_portfolio_analysis(
        csv_path,
        as_of=dt.date(2026, 12, 15),
        cfg=load_universe_config(),
        core_min_usd=1000.0,
        taxable=True,
        refresh_market=False,
        include_options=False,
        candidates_payload=candidates,
        cache_records=cache_records,
    )
    assert out["summary"]["core_count"] == 6
    assert out["summary"]["small_count"] == 4
    assert out["summary"]["delisted_count"] == 2
    # Live mark-to-market override on DLTR: 220 * 150.0 = 33,000
    dltr = next(p for p in out["core_positions"] if p["symbol"] == "DLTR")
    assert dltr["live_market_value"] == pytest.approx(33000.0)
    assert dltr["technicals"]["trend"] == "UPTREND"
    assert dltr["screen_overlap"]["bucket"] == 1

    # Conflicting NVD vs NVDA pair detected with exact 2x delta math
    conflicts = out["risk_diagnostics"]["conflicting_pairs"]
    assert len(conflicts) == 1
    c0 = conflicts[0]
    assert c0["long_symbol"] == "NVDA" and c0["inverse_symbol"] == "NVD"
    assert c0["effective_short_exposure"] == pytest.approx(16909.43 * 2.0)
    assert c0["net_exposure_usd"] == pytest.approx(39409.45 - 16909.43 * 2.0, abs=0.02)

    # Decay & tax calendar
    assert set(out["risk_diagnostics"]["leveraged_decay_summary"]["symbols"]) == {"NVD", "UVIX", "ULTY"}
    tax = out["risk_diagnostics"]["tax_calendar"]
    assert tax["days_left_in_tax_year"] == 16
    assert tax["wash_sale_clear_date"] == "2027-01-15"
    assert tax["bankrupt_or_corp_cost_basis_usd"] == pytest.approx(580.67)


def test_portfolio_section_allows_goog_while_cards_keep_blocking_goog(tmp_path: Path) -> None:
    out = build_portfolio_analysis(
        _write_csv(tmp_path),
        as_of=dt.date(2026, 12, 15),
        refresh_market=False,
        include_options=False,
    )
    port_md = render_deterministic_portfolio_markdown(out)
    assert "GOOG" in port_md and "NVD" in port_md and "UVIX" in port_md

    base_report = (
        "# Equity Pulse Daily Research Brief — 2026-12-15\n\n"
        "## Plain-English Summary\n- **Market Mood**: Steady.\n\n"
        "## Investing Recommendations (Long)\nNo Investing (Long) setups today.\n\n"
        "## Short Recommendations\nNo Short setups today.\n"
    )
    merged = insert_section(base_report, "## Portfolio Action Plan", port_md)
    res = validate_report_text(merged, {"buckets": {"bucket_1": [], "bucket_2": [], "bucket_3": []}})
    assert res.ok, res.errors
    assert res.cards_checked == 0

    # HTML rendering shows Portfolio Action Plan, conflict alert, core table, small cleanup details, and no banned word
    html = render_report_html(merged, {"run_date": "2026-12-15", "buckets": {}}, portfolio_payload=out)
    assert "Portfolio Action Plan" in html
    assert "Conflicting Hedge (NVD vs NVDA)" in html
    assert "Small Lots, Leveraged Dust" in html
    assert "blocklist" not in html.lower()

    # Mobile digest picks up top portfolio priority lines
    digest = format_mobile_digest(merged)
    assert "Portfolio Priority Actions" in digest


def test_cli_analyze_portfolio_and_render_html(tmp_path: Path, capsys) -> None:
    csv_path = _write_csv(tmp_path)
    out_json = tmp_path / "portfolio_2026-12-15.json"
    out_md = tmp_path / "portfolio_2026-12-15.md"
    args = cli.build_parser().parse_args([
        "analyze-portfolio", "--date", "2026-12-15", "--positions", str(csv_path),
        "--no-refresh", "--skip-options", "--no-cache",
        "--output", str(out_json), "--write-markdown", str(out_md),
    ])
    assert cli.cmd_analyze_portfolio(args) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True and printed["conflicting_pairs"] == 1
    assert out_json.exists() and out_md.exists()

    rep = tmp_path / "2026-12-15.md"
    rep.write_text("# Brief\n\n## Portfolio Action Plan\n" + out_md.read_text(encoding="utf-8"), encoding="utf-8")
    dated_html, _ = write_report_dashboard(rep, None, output_dir=tmp_path, portfolio_path=out_json)
    assert "Portfolio Action Plan" in dated_html.read_text(encoding="utf-8")
