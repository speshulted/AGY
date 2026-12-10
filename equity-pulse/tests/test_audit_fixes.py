"""Regression tests for the Sol audit of the build (outputs/spec-audits/daily-brief-build-sol-2026-12-01.md)."""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import time
from pathlib import Path

try:  # the Claude Code runner lives only in the colleague fork; its tests are skipped here (conftest.py)
    import run_daily
except ModuleNotFoundError:
    run_daily = None
from src.ledger.store import SignalLedger
from tests.driver_support import Env
from tests.test_ledger import RUN, iwm_series, run_one, sig, weekdays_after
from tests.test_selfcheck import et, line, run_checks


# finding 1: a failed call that reports a cost still counts its cost
def test_failed_call_with_an_envelope_logs_its_cost(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run(FAKE_CLAUDE_MODE="errorcost")
    assert r.returncode == 4, r.stderr
    calls = w.jsonl("llm_calls.jsonl")
    assert calls and all(not c["ok"] for c in calls)
    assert sum(c["total_cost_usd"] for c in calls) >= 0.2


# finding 2: --check never creates or migrates the ledger
def test_read_only_ledger_does_not_create_tables(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
    before = db.read_bytes()
    SignalLedger(db, read_only=True)
    assert db.read_bytes() == before
    with sqlite3.connect(db) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert names == {"unrelated"}


# finding 3: an empty, fresh lock is someone else's run that has not written its PID yet
def test_fresh_empty_lock_is_not_taken_over_but_an_old_one_is(tmp_path: Path) -> None:
    lock = tmp_path / "run.lock"
    lock.write_text("", encoding="utf-8")
    assert run_daily.acquire_lock(lock) is False
    old = time.time() - run_daily.LOCK_UNREADABLE_GRACE_S - 5
    os.utime(lock, (old, old))
    assert run_daily.acquire_lock(lock) is True
    assert lock.read_text(encoding="utf-8").strip() == str(os.getpid())
    run_daily.release_lock(lock)


# finding 4: a re-render keeps the exact model ID of the finished brief
def test_rerender_keeps_the_exact_model_id(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    assert w.run().returncode == 0
    assert w.run().returncode == 0
    rows = w.jsonl("runs.jsonl")
    assert [r["outcome"] for r in rows] == ["brief", "rerender", "rerender"]
    assert {r["model_id"] for r in rows} == {"claude-sonnet-fake-1"}


# finding 5: model-written stop/target never reach the ledger. Since review item 3 (2026-12-03) code rewrites the
# level lines from the screen JSON, so the card survives with the screen's levels instead of failing the day.
def test_card_with_invented_stop_and_target_records_the_screen_levels(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run(FAKE_CLAUDE_MODE="badlevels")
    assert r.returncode == 0, r.stderr
    assert w.jsonl("runs.jsonl")[0]["outcome"] == "brief"
    import sqlite3

    with sqlite3.connect(w.data / "signal_ledger.db") as conn:
        rows = {t: (s, g) for t, s, g in conn.execute("SELECT ticker, stop_price, target_price FROM signals")}
    assert rows["AAAA"] == (95.0, 112.0)


# finding 6: a stock first priced after the no-bar window is NO_ENTRY whenever grading runs
def test_ticker_resuming_after_five_iwm_days_is_no_entry(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 8)
    late = [{"date": x, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0} for x in d[5:]]
    _, _, g = run_one(tmp_path, sig("LATE"), {"IWM": iwm_series(d, 200.0, 200.0), "LATE": late})
    assert g["verdict"] == "NO_ENTRY" and g["exit_date"] == d[4] and g["entry_fill"] is None


# boundary coverage, not a fix detector (the session-six test above is the one that catches a missing cutoff)
def test_ticker_first_priced_on_the_cutoff_day_enters(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 8)
    bars = [{"date": x, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0} for x in d[4:]]
    _, _, g = run_one(tmp_path, sig("EDGE"), {"IWM": iwm_series(d, 200.0, 200.0), "EDGE": bars})
    assert g["verdict"] != "NO_ENTRY" and g["entry_date"] == d[4]


def _level_case(stop: float, target: float, entry_hi: float = 101.0):
    from src.validate import validate_report_text

    cands = {"run_date": "2026-11-20", "buckets": {"bucket_1": [{
        "ticker": "ACME", "bucket": 1, "direction": "LONG", "market_cap": 2.5e8, "ref_price": 100.0, "rvol_20d": 2.0,
        "entry_low": 99.0, "entry_high": 101.0, "stop_price": 95.0, "target_price": 112.0, "sec_urls": [], "warnings": []}],
        "bucket_2": [], "bucket_3": []}}
    report = (
        "# Brief\n\n### [LONG] ACME — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: test.\n"
        "- **Ref Price**: $100.00 | **RVOL**: 2.00x\n"
        f"- **Entry Zone**: $99.00 - ${entry_hi:.2f} | **Stop Price**: ${stop:.2f} | **Target Price**: ${target:.2f}\n"
        "- **How this fails (Invalidation)**: a close below the stop.\n"
    )
    return validate_report_text(report, cands)


def test_levels_off_by_a_dollar_are_refused_and_screen_levels_are_recorded() -> None:
    nudged = _level_case(94.0, 114.0)  # passes 2% and R:R, but is not the screen's plan
    assert not nudged.ok and "Stop Price" in "\n".join(nudged.errors)
    exact = _level_case(95.0, 112.0)
    assert exact.ok, exact.errors
    s = exact.parsed_signals[0]
    assert (s["entry_low"], s["entry_high"], s["stop_price"], s["target_price"]) == (99.0, 101.0, 95.0, 112.0)


# wake audit finding 3: a scheduled retry after a finished brief writes nothing; on an unfinished day it runs
def test_retry_after_a_finished_brief_writes_nothing(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    r = w.run("--retry")
    assert r.returncode == 0, r.stderr
    assert [x["outcome"] for x in w.jsonl("runs.jsonl")] == ["brief"]


def test_retry_on_an_unfinished_day_runs_the_brief(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run("--retry")
    assert r.returncode == 0, r.stderr
    assert [x["outcome"] for x in w.jsonl("runs.jsonl")] == ["brief"]


# wake re-read finding 1: a render_error day is retried until a re-render succeeds, then left alone
def test_retry_rerenders_a_render_error_day_once(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run(EP_FORCE_RENDER_FAIL="1").returncode == 4
    assert w.run("--retry").returncode == 0
    assert w.run("--retry").returncode == 0
    assert [x["outcome"] for x in w.jsonl("runs.jsonl")] == ["render_error", "rerender"]


# wake re-read finding 2: the critic's call is reserved before any analyst runs. Since the 2026-12-03 review the day
# writes up as many candidates as fit beside that reserve instead of making no call at all.
def test_critic_is_reserved_and_only_the_candidates_that_fit_are_written_up(tmp_path: Path) -> None:
    from tests.test_driver import call_row

    w = Env(tmp_path)
    w.write_calls([call_row("2026-12-02", "2026-12-02T10:00:00Z", 0.01) for _ in range(2)])  # 2 of 4 calls used
    r = w.run("--retry")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert w.fake_calls() == 2 and line["outcome"] == "brief" and len(line["over_budget"]) == 2
    assert line["cards"] == 1  # the critic saw only the one candidate that was written up


def test_budget_page_when_not_even_one_write_up_and_the_critic_fit(tmp_path: Path) -> None:
    from tests.test_driver import call_row

    w = Env(tmp_path)
    w.write_calls([call_row("2026-12-02", "2026-12-02T10:00:00Z", 0.01) for _ in range(3)])  # 3 of 4 calls used
    assert w.run("--retry").returncode == 0
    assert w.fake_calls() == 0 and w.jsonl("runs.jsonl")[0]["outcome"] == "budget"


# wake audit finding 1: every run asks Windows to stay awake before it starts work
def test_main_holds_the_pc_awake_before_taking_the_lock(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(run_daily, "_hold_awake", lambda: calls.append("awake") or True)
    monkeypatch.setattr(run_daily, "acquire_lock", lambda p: calls.append("lock") or False)
    assert run_daily.main([]) == 3
    assert calls == ["awake", "lock"]


# tail audit finding 3: a one-cent change shows a different exit on the card than the one scored
def test_level_off_by_one_cent_is_refused() -> None:
    cent = _level_case(94.99, 112.0)
    assert not cent.ok and "Stop Price" in "\n".join(cent.errors)


# tail audit finding 2: a card that omits its entry/stop/target lines is refused, not filled in from the screen
def test_card_without_price_lines_is_refused() -> None:
    from src.validate import validate_report_text

    good = _level_case(95.0, 112.0)
    assert good.ok
    cands = {"run_date": "2026-11-20", "buckets": {"bucket_1": [{
        "ticker": "ACME", "bucket": 1, "direction": "LONG", "market_cap": 2.5e8, "ref_price": 100.0, "rvol_20d": 2.0,
        "entry_low": 99.0, "entry_high": 101.0, "stop_price": 95.0, "target_price": 112.0, "sec_urls": [], "warnings": []}],
        "bucket_2": [], "bucket_3": []}}
    report = (
        "# Brief\n\n### [LONG] ACME — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: test.\n"
        "- **Ref Price**: $100.00 | **RVOL**: 2.00x\n"
        "- **How this fails (Invalidation)**: a close below the stop.\n"
    )
    res = validate_report_text(report, cands)
    assert not res.ok and any("missing Entry / Stop / Target" in e for e in res.errors)


def test_legacy_run_lines_without_kind_count_as_scheduled(monkeypatch) -> None:
    class R:
        returncode, stdout = 1, ""

    monkeypatch.setattr(run_daily.selfcheck.subprocess, "run", lambda *a, **k: R())
    got = run_checks(et(2026, 12, 2, 9), [line("2026-12-02")], (10,), probe_schtasks=True)
    assert got[10].status == "FAIL"


# control (not a fix detector): a ticker priced inside the window enters as before
def test_ticker_priced_inside_the_window_still_enters(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 8)
    bars = [{"date": x, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0} for x in d[2:]]
    _, _, g = run_one(tmp_path, sig("SLOW"), {"IWM": iwm_series(d, 200.0, 200.0), "SLOW": bars})
    assert g["verdict"] != "NO_ENTRY" and g["entry_date"] == d[2]


# finding 7: a missing task FAILs once a scheduled run has happened
def test_missing_task_fails_after_a_scheduled_run(monkeypatch) -> None:
    class R:
        returncode, stdout = 1, ""

    monkeypatch.setattr(run_daily.selfcheck.subprocess, "run", lambda *a, **k: R())
    now = et(2026, 12, 2, 9)
    first = run_checks(now, [line("2026-12-02", kind="manual")], (10,), probe_schtasks=True)
    assert first[10].status == "INFO"
    after = run_checks(now, [line("2026-12-02", kind="scheduled")], (10,), probe_schtasks=True)
    assert after[10].status == "FAIL"
