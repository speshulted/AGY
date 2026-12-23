"""Tests for covered-call timing alerts, daily digest integration, deduplication, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from src import cli
from src.notify.push import (
    format_covered_call_alerts,
    format_mobile_digest,
    send_covered_call_alerts,
    send_notifications,
)
from src.portfolio import evaluate_covered_call_timing, select_actionable_covered_calls


def _sample_portfolio(opportunities: list[dict]) -> dict:
    return {
        "run_date": "2026-12-18",
        "core_positions": [
            {"symbol": "VGNT", "live_price": 49.0, "avg_cost": 42.4, "open_orders": []},
            {"symbol": "GOOG", "live_price": 300.0, "avg_cost": 289.18, "open_orders": []},
        ],
        "risk_diagnostics": {
            "options_opportunities": opportunities,
        },
    }


def _ready_opp(
    symbol: str = "VGNT",
    strike: float = 55.0,
    exp: str = "2027-01-15",
    above_avg: bool = True,
    pre_earnings: bool = True,
    ann_yield: float = 28.5,
) -> dict:
    return {
        "symbol": symbol,
        "live_price": 49.0,
        "avg_cost": 42.4,
        "uncovered_contracts": 1,
        "covered_contracts_open": 0,
        "has_open_orders": False,
        "expiration": exp,
        "dte": 28,
        "is_monthly": True,
        "range_20d_pos": 0.85,
        "expires_before_earnings": pre_earnings,
        "days_to_earnings": 62 if pre_earnings else 15,
        "timing_status": "ADVANTAGEOUS_NOW",
        "reason": "Price is near upper 20-day range with liquid calls.",
        "target_contract": {
            "expiration": exp,
            "dte": 28,
            "strike": strike,
            "otm_pct": 12.2,
            "above_avg_cost": above_avg,
            "bid": 1.05,
            "ask": 1.25,
            "mid": 1.15,
            "spread_pct": 17.4,
            "crossed_quote": False,
            "open_interest": 210,
            "iv_pct": 54.0,
            "premium_per_contract_usd": 115.0,
            "annualized_yield_pct": ann_yield,
            "effective_exit_price": strike + 1.15,
            "liquid": True,
        },
    }


def test_crossed_quote_is_marked_illiquid_and_not_alerted() -> None:
    pos = {
        "symbol": "VGNT",
        "live_price": 49.0,
        "avg_cost": 42.4,
        "uncovered_lot_contracts": 1,
        "covered_call_contracts_open": 0,
        "preliminary_action": "HOLD_OR_COVERED_CALL",
        "live_gain_usd": 660.0,
        "technicals": {"ema20": 45.0, "high_20d": 50.0, "low_20d": 41.0, "days_to_earnings": 62},
    }
    quotes = [
        {"strike": 55.0, "bid": 1.80, "ask": 1.50, "last": 1.60, "open_interest": 300, "iv": 0.55},
    ]
    res = evaluate_covered_call_timing(pos, quotes, "2027-01-15", 28, True, days_left_tax_year=13, taxable=True)
    assert res["timing_status"] == "SKIP_ILLIQUID"
    assert res["target_contract"]["crossed_quote"] is True
    assert res["target_contract"]["liquid"] is False


def test_select_actionable_covered_calls_filters_correctly() -> None:
    vgnt_ok = _ready_opp("VGNT", strike=55.0, above_avg=True, pre_earnings=True, ann_yield=28.5)
    goog_earn = _ready_opp("GOOG", strike=330.0, above_avg=True, pre_earnings=False, ann_yield=35.0)
    kss_below = _ready_opp("KSS", strike=25.0, above_avg=False, pre_earnings=True, ann_yield=31.0)
    wait_item = dict(_ready_opp("DLTR"), timing_status="WAIT_FOR_BOUNCE")
    tax_item = dict(_ready_opp("SLV"), timing_status="HOLD_OFF_TAX_HARVEST")

    payload = _sample_portfolio([goog_earn, wait_item, tax_item, kss_below, vgnt_ok])
    all_ready = select_actionable_covered_calls(payload)
    assert [x["symbol"] for x in all_ready] == ["VGNT", "KSS", "GOOG"]

    pre_only = select_actionable_covered_calls(payload, require_pre_earnings=True)
    assert [x["symbol"] for x in pre_only] == ["VGNT", "KSS"]

    both = select_actionable_covered_calls(payload, require_pre_earnings=True, require_above_cost=True)
    assert [x["symbol"] for x in both] == ["VGNT"]


def test_notify_with_portfolio_includes_covered_call_alerts(tmp_path: Path) -> None:
    rep = tmp_path / "2026-12-18.md"
    rep.write_text("# Equity Pulse Daily Research Brief — 2026-12-18\n\n## Plain-English Summary\n- **Market Mood**: Steady.\n", encoding="utf-8")
    port = tmp_path / "portfolio_2026-12-18.json"
    port.write_text(json.dumps(_sample_portfolio([_ready_opp("VGNT", strike=55.0)])), encoding="utf-8")

    out = send_notifications(rep, dry_run=True, portfolio_path=port)
    assert out["covered_call_alerts"] == 1
    assert out["covered_call_symbols"] == ["VGNT"]
    assert "Covered Call Alerts (Ready Now)" in out["digest"]
    assert "VGNT" in out["digest"]
    assert "Covered Call Alert" in out["email_subject"]
    assert "Schwab Blueprint (Research-Only)" in out["email_body"]

    # Digest formatting alone works cleanly too
    compact = format_covered_call_alerts([_ready_opp("VGNT", strike=55.0)], as_of="2026-12-18", compact=True)
    assert "Sell to Open 2027-01-15" in compact
    assert format_mobile_digest(rep.read_text(encoding="utf-8"), covered_calls=[_ready_opp("VGNT")])


def test_send_covered_call_alerts_deduplicates_per_day(tmp_path: Path, monkeypatch) -> None:
    state = tmp_path / "cc_state.json"
    payload = _sample_portfolio([_ready_opp("VGNT", strike=55.0)])

    sent_calls: list[dict] = []

    def fake_dispatch(digest: str, *, email_subject: str, email_body: str, dry_run: bool = False, timeout: float = 10.0) -> dict:
        sent_calls.append({"subject": email_subject, "digest": digest})
        return {"dry_run": dry_run, "sent": ["smtp"], "errors": [], "digest": digest}

    monkeypatch.setattr("src.notify.push._dispatch_channels", fake_dispatch)

    # First run sends and records state
    r1 = send_covered_call_alerts(payload, as_of="2026-12-18", state_path=state)
    assert r1["new_alert_count"] == 1
    assert r1["sent"] == ["smtp"]
    assert len(sent_calls) == 1

    # Second run same day with same strike skips sending
    r2 = send_covered_call_alerts(payload, as_of="2026-12-18", state_path=state)
    assert r2["new_alert_count"] == 0
    assert r2["skipped_reason"] == "already_notified_today"
    assert len(sent_calls) == 1

    # Force bypasses deduplication
    r3 = send_covered_call_alerts(payload, as_of="2026-12-18", state_path=state, force=True)
    assert r3["new_alert_count"] == 1
    assert len(sent_calls) == 2

    # Different strike alerts cleanly without force
    payload_new_strike = _sample_portfolio([_ready_opp("VGNT", strike=50.0)])
    r4 = send_covered_call_alerts(payload_new_strike, as_of="2026-12-18", state_path=state)
    assert r4["new_alert_count"] == 1
    assert len(sent_calls) == 3


def test_cli_check_covered_calls_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    pos_csv = tmp_path / "positions.csv"
    pos_csv.write_text(
        '"Positions for account Test as of 10:00 AM ET, 2026/12/18"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Gain $ (Gain/Loss $)","Gain % (Gain/Loss %)","% of Acct (% of Account)","Asset Type"\n'
        '"VGNT","VERSIGENT LTD F","101","$49.00","$4,949.00","$4,282.80","$666.20","15.56%","100.00%","Equity"\n',
        encoding="utf-8",
    )

    fake_analysis = _sample_portfolio([_ready_opp("VGNT", strike=55.0)])
    monkeypatch.setattr("src.portfolio.build_portfolio_analysis", lambda *a, **kw: fake_analysis)

    rc = cli.main(
        [
            "check-covered-calls",
            "--date",
            "2026-12-18",
            "--positions",
            str(pos_csv),
            "--state-file",
            str(tmp_path / "state.json"),
            "--dry-run",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["status_counts"]["ADVANTAGEOUS_NOW"] == 1
    assert out["notification"]["new_alert_count"] == 1
    assert out["notification"]["symbols"] == ["VGNT"]


def test_cli_check_covered_calls_fails_loudly_on_total_offline_outage(tmp_path: Path, monkeypatch, capsys) -> None:
    pos_csv = tmp_path / "positions.csv"
    pos_csv.write_text(
        '"Positions for account Test as of 10:00 AM ET, 2026/12/18"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Gain $ (Gain/Loss $)","Gain % (Gain/Loss %)","% of Acct (% of Account)","Asset Type"\n'
        '"VGNT","VERSIGENT LTD F","101","$49.00","$4,949.00","$4,282.80","$666.20","15.56%","100.00%","Equity"\n',
        encoding="utf-8",
    )
    existing_port = tmp_path / "portfolio_2026-12-21.json"
    existing_port.write_text('{"preserved": true}', encoding="utf-8")

    offline_analysis = {
        "run_date": "2026-12-21",
        "core_positions": [
            {"symbol": "VGNT", "price_source": "positions_csv", "live_price": 49.0, "avg_cost": 42.4},
        ],
        "risk_diagnostics": {"options_opportunities": []},
    }
    monkeypatch.setattr("src.portfolio.build_portfolio_analysis", lambda *a, **kw: offline_analysis)
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)

    rc = cli.main(
        [
            "check-covered-calls",
            "--date",
            "2026-12-21",
            "--positions",
            str(pos_csv),
            "--state-file",
            str(tmp_path / "state.json"),
            "--save-portfolio",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "live_market_fetch_failed"
    assert out["live_priced_count"] == 0
    assert json.loads(existing_port.read_text(encoding="utf-8")) == {"preserved": True}
