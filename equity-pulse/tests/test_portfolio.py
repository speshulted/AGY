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


def test_parse_active_option_and_split_lot_etf(tmp_path: Path) -> None:
    csv_text = '''"Positions for account Stonks ...351 as of 05:57 PM ET, 2026/12/17"

"Symbol","Description","Qty (Quantity)","Price","Price Chng $ (Price Change $)","Price Chng % (Price Change %)","Mkt Val (Market Value)","Day Chng $ (Day Change $)","Day Chng % (Day Change %)","Cost Basis","Gain % (Gain/Loss %)","Gain $ (Gain/Loss $)","Ratings","Reinvest?","Reinvest Capital Gains?","% of Acct (% of Account)","Asset Type",
"GOOG","ALPHABET INC CLASS C","497.2","274.00","12.04","4.6%","$136,232.80","$5,986.29","4.6%","$143,778.18","-5.25%","-$7,545.38","C","No","N/A","36.89%","Equity",
"SPXL","DIREXION DAILY S&P500 BULL 3X SHARES","0.0494","209.62","17.01","8.83%","$10.36","$0.84","8.83%","N/A","16.24%","$31.16","--","Yes","N/A","N/A","ETFs & Closed End Funds",
"SPXL","DIREXION DAILY S&P500 BULL 3X SHARES","1.0147","209.62","17.01","8.83%","$212.70","$17.26","8.83%","N/A","16.24%","$31.16","--","No","N/A","N/A","ETFs & Closed End Funds",
"GOOG 01/15/2027 290.00 C","CALL ALPHABET INC $290 EXP 01/15/27","-1","5.325","2.615","96.49%","-$532.50","-$261.50","-96.49%","-$277.33","-92.01%","-$255.17","-","N/A","N/A","-","Option",
"Cash & Cash Investments","--","--","--","--","--","$71,279.44","$6.59","0.01%","--","--","--","--","--","--","19.3%","Cash and Money Market",
'''
    p = tmp_path / "positions.csv"
    p.write_text(csv_text, encoding="utf-8")
    out = build_portfolio_analysis(p, as_of=dt.date(2026, 12, 17), refresh_market=False, include_options=False)
    goog = next(x for x in out["core_positions"] if x["symbol"] == "GOOG")
    assert goog["optionable_lot_contracts"] == 4
    assert goog["covered_call_contracts_open"] == 1
    assert goog["uncovered_lot_contracts"] == 3
    assert len(out["risk_diagnostics"]["active_options"]) == 1
    assert out["summary"]["delisted_count"] == 0
    assert len(out["small_cleanup_groups"]["bankrupt_or_corp_action"]) == 0
    assert len(out["small_cleanup_groups"]["active_options"]) == 1
    spxl_lots = [x for x in out["small_positions"] if x["symbol"] == "SPXL"]
    assert len(spxl_lots) == 1
    assert spxl_lots[0]["qty"] == pytest.approx(1.0641)
    assert spxl_lots[0]["live_market_value"] == pytest.approx(223.06)
    assert spxl_lots[0]["live_gain_usd"] == pytest.approx(31.16)
    html = render_report_html("# Brief\n\n## Portfolio Action Plan\n- Plan", {"run_date": "2026-12-17", "buckets": {}}, portfolio_payload=out)
    assert "Active Options (1)" in html
    assert "Active Option" in html


def test_evaluate_covered_call_timing_states() -> None:
    from src.portfolio import evaluate_covered_call_timing

    quotes_good = [
        {"strike": 290.0, "bid": 5.10, "ask": 5.55, "last": 5.35, "open_interest": 8767, "volume": 1609, "iv": 0.354},
        {"strike": 300.0, "bid": 2.80, "ask": 2.85, "last": 2.98, "open_interest": 20517, "volume": 4363, "iv": 0.337},
    ]
    # 1. WAIT_FOR_BOUNCE: lower half of 20d range & below EMA20
    pos_goog = {
        "symbol": "GOOG", "live_price": 275.29, "avg_cost": 289.18, "uncovered_lot_contracts": 3,
        "covered_call_contracts_open": 1, "preliminary_action": "MANAGE_CONCENTRATION_OR_HEDGE",
        "live_gain_usd": -6903.99,
        "technicals": {"ema20": 276.18, "high_20d": 298.15, "low_20d": 255.82, "resistance_level": 295.77,
                       "resistance_label": "50-day avg", "days_to_earnings": 48},
    }
    res_goog = evaluate_covered_call_timing(pos_goog, quotes_good, "2027-01-15", 29, True, 14, True)
    assert res_goog["timing_status"] == "WAIT_FOR_BOUNCE"
    assert res_goog["target_contract"]["strike"] == 300.0
    assert res_goog["expires_before_earnings"] is True

    # 2. ADVANTAGEOUS_NOW: upper half of 20d range & above EMA20
    pos_ready = dict(pos_goog, live_price=288.0, technicals={**pos_goog["technicals"], "ema20": 280.0})
    quotes_ready = [
        {"strike": 310.0, "bid": 3.40, "ask": 3.60, "last": 3.50, "open_interest": 5000, "volume": 900, "iv": 0.35},
    ]
    res_ready = evaluate_covered_call_timing(pos_ready, quotes_ready, "2027-01-15", 29, True, 14, True)
    assert res_ready["timing_status"] == "ADVANTAGEOUS_NOW"

    # 3. HOLD_OFF_TAX_HARVEST: taxable year-end harvest candidate with liquid options
    pos_slv = {
        "symbol": "SLV", "live_price": 39.29, "avg_cost": 66.83, "uncovered_lot_contracts": 1,
        "covered_call_contracts_open": 0, "preliminary_action": "TAX_LOSS_HARVEST_OR_TRIM",
        "live_gain_usd": -2753.50,
        "technicals": {"ema20": 38.50, "high_20d": 43.30, "low_20d": 34.48, "resistance_level": 42.55,
                       "resistance_label": "50-day avg", "days_to_earnings": None},
    }
    quotes_slv = [{"strike": 42.0, "bid": 1.05, "ask": 1.08, "last": 1.06, "open_interest": 7531, "volume": 500, "iv": 0.468}]
    res_slv = evaluate_covered_call_timing(pos_slv, quotes_slv, "2027-01-15", 29, True, 14, True)
    assert res_slv["timing_status"] == "HOLD_OFF_TAX_HARVEST"
    assert res_slv["if_holding_instead"] == "ADVANTAGEOUS_NOW"

    # 4. WAIT_LOW_YIELD: tiny premium ($8/contract)
    pos_et = {
        "symbol": "ET", "live_price": 18.68, "avg_cost": 19.77, "uncovered_lot_contracts": 2,
        "covered_call_contracts_open": 0, "preliminary_action": "HOLD_WATCH", "live_gain_usd": -218.36,
        "technicals": {"ema20": 18.60, "high_20d": 19.50, "low_20d": 18.21, "resistance_level": 19.54,
                       "resistance_label": "50-day avg", "days_to_earnings": 61},
    }
    quotes_et = [{"strike": 20.0, "bid": 0.07, "ask": 0.09, "last": 0.08, "open_interest": 116287, "volume": 400, "iv": 0.223}]
    res_et = evaluate_covered_call_timing(pos_et, quotes_et, "2027-01-15", 29, True, 14, True)
    assert res_et["timing_status"] == "WAIT_LOW_YIELD"

    # 5. SKIP_ILLIQUID: $0 bid
    quotes_bad = [{"strike": 83.0, "bid": 0.0, "ask": 0.25, "last": 0.20, "open_interest": 24, "volume": 0, "iv": 0.152}]
    res_vo = evaluate_covered_call_timing(pos_et | {"symbol": "VO", "live_price": 79.15}, quotes_bad, "2027-01-15", 29, True, 14, True)
    assert res_vo["timing_status"] == "SKIP_ILLIQUID"


def test_parse_orders_csv_and_attach_to_portfolio(tmp_path: Path) -> None:
    from src.portfolio import parse_orders_csv, render_deterministic_portfolio_markdown

    pos_csv = tmp_path / "positions.csv"
    pos_csv.write_text(
        '"Positions for account Stonks ...351 as of 06:12 PM ET, 2026/12/18"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Price Chng $","Price Chng %","Mkt Val (Market Value)","Day Chng $","Day Chng %","Cost Basis","Gain %","Gain $","Ratings","Reinvest?","Reinvest Capital Gains?","% of Acct","Asset Type",\n'
        '"DLTR","DOLLAR TREE INC","110","148.728","1.228","0.83%","$16,360.08","$135.08","0.83%","$13,072.02","25.15%","$3,288.06","C","No","N/A","4.25%","Equity",\n'
        '"KMX","CARMAX INC","100","60.63","4.34","7.71%","$6,063.00","$213.00","3.64%","$5,850.00","3.64%","$213.00","C","No","N/A","1.58%","Equity",\n'
        '"Cash & Cash Investments","--","--","--","--","--","$39,600.28","--","--","--","--","--","--","--","--","10.3%","Cash and Money Market",\n',
        encoding="utf-8",
    )
    orders_csv = tmp_path / "orders.csv"
    orders_csv.write_text(
        "Symbol,Strategy Name,Name of Security,Status,Action,Quantity|Face Value,Price,Timing,Fill Price,Fill Price is Average,Time and Date(ET),Last Activity Date(ET),Reinvest Capital Gains,Order Number\n"
        'DLTR,,DOLLAR TREE INC,Open,Sell,110 Shares,Trailing stop mark 10.00 % mark(Trigger: $136.80),GTC,-,No,3:30 PM 12/16/2026,3:30 PM 12/16/2026,,1009035403248\n'
        'KMX,,CARMAX INC,Open,Sell,100 Shares,Limit $65.00,GTC,-,No,9:34 AM 12/18/2026,9:34 AM 12/18/2026,,1009048838027\n'
        'THLEF,,THALES,Filled,Sell,26 Shares,Limit $272.54,Day,$273.55,No,5:47 PM 12/17/2026,9:30 AM 12/18/2026,,1009046439527\n'
        'GENC 12/18/2026 20.00 C,,GENCOR INDS INC 12/18/2026 $20 Call,Canceled,Sell to close,1 Contract,Limit $0.50,Day,-,No,10:04 AM 12/18/2026,4:11 PM 12/18/2026,,1009049777802\n',
        encoding="utf-8",
    )

    parsed_orders = parse_orders_csv(orders_csv)
    assert len(parsed_orders["open_orders"]) == 2
    assert len(parsed_orders["filled_orders"]) == 1
    assert len(parsed_orders["canceled_orders"]) == 1

    out = build_portfolio_analysis(
        pos_csv,
        as_of=dt.date(2026, 12, 18),
        refresh_market=False,
        include_options=False,
    )
    assert out["orders_source"] == str(orders_csv)
    assert out["summary"]["open_orders_count"] == 2
    by_sym = {p["symbol"]: p for p in out["core_positions"]}
    assert by_sym["DLTR"]["has_open_sell_order"] is True
    assert by_sym["DLTR"]["has_downside_stop_order"] is True
    assert by_sym["DLTR"]["open_orders"][0]["trailing_pct"] == pytest.approx(10.0)
    assert by_sym["DLTR"]["open_orders"][0]["trigger_price"] == pytest.approx(136.80)
    assert by_sym["KMX"]["has_open_sell_order"] is True
    assert by_sym["KMX"]["has_downside_stop_order"] is False
    assert by_sym["KMX"]["open_orders"][0]["limit_price"] == pytest.approx(65.0)

    sells_30d = out["risk_diagnostics"]["recent_filled_sells_30d"]
    assert len(sells_30d) == 1
    assert sells_30d[0]["symbol"] == "THLEF"
    assert sells_30d[0]["wash_sale_clear_date"] == "2027-01-18"

    md = render_deterministic_portfolio_markdown(out)
    assert "Open Standing Orders (2 total; 1 downside stop(s))" in md
    assert "Limit $65.00" in md

    html = render_report_html("# Brief\n\n## Portfolio Action Plan\n- Plan", {"run_date": "2026-12-18", "buckets": {}}, portfolio_payload=out)
    assert "Open Standing Orders (2; 1 downside stop(s))" in html



