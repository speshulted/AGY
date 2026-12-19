"""Tests for scheduled position reminders, corrective-action generation, and notification hooks."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from src import cli
from src.notify.push import send_notifications
from src.reminders import add_reminder, evaluate_due_reminders, load_reminders


def test_reminder_triggers_on_or_after_date_with_corrective_action(tmp_path: Path) -> None:
    rem_file = tmp_path / "reminders.json"
    add_reminder(
        symbol="GENC",
        remind_on="2027-02-02",
        event_date="2027-02-09",
        title="GENC Pre-Earnings & HTB Risk Review",
        note="Review 300 shares ahead of Feb 9 earnings; avoid Stop-Market on HTB small-cap.",
        only_if_held=True,
        path=rem_file,
        created_on="2026-12-18",
    )

    portfolio = {
        "core_positions": [
            {
                "symbol": "GENC",
                "qty": 300.0,
                "live_price": 19.60,
                "avg_cost": 19.96,
                "live_gain_usd": -108.0,
                "live_gain_pct": -1.8,
                "technicals": {
                    "trend": "SIDEWAYS",
                    "support_level": 17.50,
                    "support_label": "50-day avg",
                    "resistance_level": 20.56,
                    "resistance_label": "52-week high",
                },
                "open_orders": [
                    {"action": "Sell", "qty": 300.0, "price_raw": "Limit $22.00", "is_downside_stop": False}
                ],
            }
        ],
        "small_positions": [],
    }

    # Before trigger date: nothing due
    early = evaluate_due_reminders(dt.date(2027, 2, 1), portfolio_payload=portfolio, path=rem_file, mark_triggered=True)
    assert early["due_count"] == 0
    assert early["markdown"] == ""

    # On trigger date: fires with live status + corrective action and marks triggered
    out_md = tmp_path / "reminders.md"
    due = evaluate_due_reminders(
        dt.date(2027, 2, 2), portfolio_payload=portfolio, path=rem_file, mark_triggered=True, out_md=out_md
    )
    assert due["due_count"] == 1
    assert "GENC" in due["markdown"]
    assert "Stop-Limit" in due["markdown"]
    assert "$17.50" in due["markdown"]
    assert out_md.exists()

    # Subsequent day does not double-fire
    again = evaluate_due_reminders(dt.date(2027, 2, 3), portfolio_payload=portfolio, path=rem_file, mark_triggered=True)
    assert again["due_count"] == 0
    assert load_reminders(rem_file)[0]["status"] == "triggered"


def test_reminder_auto_closes_when_position_no_longer_held(tmp_path: Path) -> None:
    rem_file = tmp_path / "reminders.json"
    add_reminder(
        symbol="GENC",
        remind_on="2027-02-02",
        event_date="2027-02-09",
        title="GENC Pre-Earnings Review",
        note="Check GENC before earnings.",
        only_if_held=True,
        path=rem_file,
    )
    empty_port = {"core_positions": [], "small_positions": []}
    res = evaluate_due_reminders(dt.date(2027, 2, 2), portfolio_payload=empty_port, path=rem_file, mark_triggered=True)
    assert res["due_count"] == 0
    assert len(res["closed_not_held"]) == 1
    assert load_reminders(rem_file)[0]["status"] == "closed_not_held"


def test_cli_reminders_and_notify_subject_tag(tmp_path: Path, capsys) -> None:
    rem_file = tmp_path / "reminders.json"
    rc = cli.main(
        [
            "reminders",
            "--file",
            str(rem_file),
            "add",
            "--symbol",
            "GENC",
            "--date",
            "2027-02-02",
            "--event-date",
            "2027-02-09",
            "--title",
            "GENC Pre-Earnings & HTB Risk Review",
            "--note",
            "Check GENC ahead of Feb 9 earnings.",
        ]
    )
    assert rc == 0
    added = json.loads(capsys.readouterr().out)
    assert added["ok"] is True
    assert added["reminder"]["symbol"] == "GENC"

    rep = tmp_path / "2027-02-02.md"
    rep.write_text(
        "# Equity Pulse Daily Research Brief — 2027-02-02\n\n"
        "## Scheduled Reminders\n"
        "- **GENC — GENC Pre-Earnings & HTB Risk Review** (scheduled 2027-02-02): Check GENC ahead of Feb 9 earnings.\n",
        encoding="utf-8",
    )
    out = send_notifications(rep, dry_run=True)
    assert "[Reminder Due]" in out["email_subject"]
    assert "Scheduled Reminders (Due Today)" in out["digest"]
    assert "GENC" in out["digest"]
