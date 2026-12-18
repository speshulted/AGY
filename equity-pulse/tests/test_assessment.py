"""Hermetic tests for scheduled performance assessment checkpoints and 20/10 judging milestone triggers."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from src import cli
from src.assessment import (
    ASSESSMENT_CHECKPOINT_DATES,
    POST_INTEGRATION_MODEL,
    THRESHOLD_TRIGGER_ID,
    check_assessment_due,
    run_assessment_checkpoint,
)
from src.config import load_universe_config
from src.ledger.store import SignalLedger
from src.notify.push import format_mobile_digest
from src.render_html import render_report_html
from src.validate import insert_section, validate_report_text


def _seed_closed_pick(
    ledger: SignalLedger,
    ticker: str,
    run_date: str,
    entry_date: str,
    *,
    direction: str = "LONG",
    bucket: int = 1,
    model_id: str | None = POST_INTEGRATION_MODEL,
    status: str = "HIT_TARGET",
    excess: float = 0.04,
) -> int:
    sid = ledger.record_signal(
        {
            "run_date": run_date,
            "ticker": ticker,
            "direction": direction,
            "bucket": bucket,
            "market_cap": 1_000_000_000,
            "ref_price": 100.0,
            "entry_low": 99.0,
            "entry_high": 101.0,
            "stop_price": 95.0 if direction == "LONG" else 105.0,
            "target_price": 112.0 if direction == "LONG" else 88.0,
            "reward_risk_ratio": 2.4,
            "model_id": model_id,
            "setup_hash": "testsetup1234567" if model_id else None,
        },
        cfg=load_universe_config(),
    )
    conn = sqlite3.connect(ledger.db_path)
    try:
        exit_fill = 112.0 if (status == "HIT_TARGET" and direction == "LONG") else (
            88.0 if (status == "HIT_TARGET" and direction == "SHORT") else 95.0
        )
        conn.execute(
            """
            INSERT INTO signal_grades (
                signal_id, outcome_status, verdict, entry_date, entry_fill, entry_in_zone,
                exit_date, exit_fill, latest_date, latest_price, cost_per_side,
                excess_after_cost, market_rel_after_cost, max_favorable_excursion, max_adverse_excursion,
                graded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid, status, "BEAT" if excess > 0 else "LAGGED", entry_date, 100.0, 1,
                entry_date, exit_fill, entry_date, exit_fill, 0.001,
                excess, excess, 0.12 if excess > 0 else 0.01, -0.02,
                f"{entry_date}T21:00:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return sid


def test_hardcoded_checkpoint_dates_fire_on_or_after_and_do_not_repeat(tmp_path: Path) -> None:
    assert [c["date"] for c in ASSESSMENT_CHECKPOINT_DATES] == ["2027-01-15", "2027-02-12", "2027-06-08"]
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    ledger = SignalLedger(data_dir / "ledger.db")
    _seed_closed_pick(ledger, "AAA", "2026-12-11", "2026-12-14")

    # Before first checkpoint: not due
    early = run_assessment_checkpoint(dt.date(2027, 1, 14), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=True)
    assert early["ran"] is False and len(early["upcoming_dates"]) == 3

    # Catch-up on Jan 18 (after Jan 15): fires Jan 15 checkpoint once
    sec_md = tmp_path / "embed.md"
    hit = run_assessment_checkpoint(
        dt.date(2027, 1, 18), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=True, out_md=sec_md
    )
    assert hit["ran"] is True
    assert [t["id"] for t in hit["triggers"]] == ["checkpoint_2027-01-15"]
    assert Path(hit["markdown_path"]).exists() and Path(hit["json_path"]).exists() and sec_md.exists()

    # Next day (Jan 19): Jan 15 already marked done, Feb 12 not due yet -> does not repeat
    again = run_assessment_checkpoint(dt.date(2027, 1, 19), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=True)
    assert again["ran"] is False
    assert [u["date"] for u in again["upcoming_dates"]] == ["2027-02-12", "2027-06-08"]


def test_post_integration_threshold_20_closed_10_dates_triggers_once(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    ledger = SignalLedger(data_dir / "ledger.db")

    # Seed 19 closed post-integration picks across 10 entry dates -> still 1 short
    for i in range(19):
        day = (dt.date(2026, 12, 11) + dt.timedelta(days=i % 10)).isoformat()
        _seed_closed_pick(ledger, f"T{i:02d}", day, day)

    due19 = check_assessment_due(dt.date(2026, 12, 28), ledger, state_path=data_dir / "assessment_checkpoints.json")
    assert due19["due"] == []
    assert due19["post_integration_progress"]["closed_picks"] == 19
    assert due19["post_integration_progress"]["entry_dates"] == 10

    # Add 20th closed pick -> triggers milestone_post_integration_20_10 even before Jan 15!
    _seed_closed_pick(ledger, "T20", "2026-12-22", "2026-12-22")
    res = run_assessment_checkpoint(dt.date(2026, 12, 28), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=True)
    assert res["ran"] is True
    assert [t["id"] for t in res["triggers"]] == [THRESHOLD_TRIGGER_ID]

    # Running again next day does not re-trigger the 20/10 milestone
    res2 = run_assessment_checkpoint(dt.date(2026, 12, 29), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=True)
    assert res2["ran"] is False


def test_assessment_section_passes_validator_renders_html_and_digest(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    ledger = SignalLedger(data_dir / "ledger.db")
    _seed_closed_pick(ledger, "BHF", "2026-12-08", "2026-12-09", direction="SHORT", model_id=None, excess=0.17)
    _seed_closed_pick(ledger, "LSCC", "2026-12-11", "2026-12-14", direction="LONG", bucket=3, excess=0.10)

    sec_md = tmp_path / "section.md"
    res = run_assessment_checkpoint(
        dt.date(2026, 12, 17), ledger, data_dir=data_dir, reports_dir=rep_dir, if_due=False, force=True, out_md=sec_md
    )
    assert res["ran"] is True
    # Forced baseline run must NOT consume future hard-coded checkpoints
    due_after = check_assessment_due(dt.date(2027, 1, 15), ledger, state_path=data_dir / "assessment_checkpoints.json")
    assert [t["id"] for t in due_after["due"]] == ["checkpoint_2027-01-15"]

    base = (
        "# Equity Pulse Daily Research Brief — 2026-12-17\n\n"
        "## Plain-English Summary\n- **Market Mood**: Steady.\n\n"
        "## Investing Recommendations (Long)\nNo Investing (Long) setups today.\n\n"
        "## Short Recommendations\nNo Short setups today.\n"
    )
    merged = insert_section(base, "## Performance Assessment", sec_md.read_text(encoding="utf-8"))
    val = validate_report_text(merged, {"buckets": {"bucket_1": [], "bucket_2": [], "bucket_3": []}})
    assert val.ok, val.errors

    html = render_report_html(merged, {"run_date": "2026-12-17", "buckets": {}})
    assert "Performance Assessment (Scheduled Milestone)" in html
    assert "blocklist" not in html.lower()

    digest = format_mobile_digest(merged)
    assert "Milestone Assessment" in digest


def test_cli_assess_performance_if_due(monkeypatch, tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    ledger = SignalLedger(data_dir / "signal_ledger.db")
    _seed_closed_pick(ledger, "AAA", "2026-12-11", "2026-12-14")
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "REPORTS_DIR", rep_dir)
    monkeypatch.setattr(cli, "SignalLedger", lambda: ledger)

    args = cli.build_parser().parse_args(["assess-performance", "--date", "2026-12-17", "--if-due"])
    assert cli.cmd_assess_performance(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ran"] is False
    assert [u["date"] for u in payload["upcoming_dates"]] == ["2027-01-15", "2027-02-12", "2027-06-08"]
