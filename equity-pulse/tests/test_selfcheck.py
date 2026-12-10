"""Self-check: each numbered check with a failing and a passing fixture, plus the driver's 'stopped' page."""

import dataclasses
import datetime as dt
import os
import time
from pathlib import Path

import pytest

from src import selfcheck
from src.config import load_universe_config
from src.ledger.store import SignalLedger
from tests.driver_support import Env
from tests.test_ledger import RUN, bar, flat_then_close, fetcher_for, iwm_series, sig, weekdays_after

CFG = load_universe_config()
NY = selfcheck.NY


def et(y: int, m: int, d: int, h: int = 9, mi: int = 0) -> dt.datetime:
    return dt.datetime(y, m, d, h, mi, tzinfo=NY)


def line(date: str, outcome: str = "brief", **kw) -> dict:
    row = {"run_date": date, "outcome": outcome, "exit_code": 0, "universe": 100, "with_bars": 95, "grade_ok": True}
    row.update(kw)
    return row


def run_checks(now: dt.datetime, runs: list[dict], include: tuple[int, ...], **kw) -> dict[int, selfcheck.Check]:
    return {c.num: c for c in selfcheck.evaluate(now, runs, kw.pop("calls", []), CFG, include=include, **kw)}


# ---- check 1 ------------------------------------------------------------------------------------------------

def test_check1_line_two_weekdays_back_fails() -> None:
    c = run_checks(et(2026, 12, 2), [line("2026-11-30")], (1,))[1]
    assert c.status == "FAIL" and "2026-12-02" in c.text


def test_check1_monday_morning_with_friday_line_passes() -> None:
    assert run_checks(et(2026, 12, 7, 7, 0), [line("2026-12-04")], (1,))[1].status == "PASS"


def test_check1_tuesday_0745_with_tuesday_line_passes() -> None:
    assert run_checks(et(2026, 12, 1, 7, 45), [line("2026-12-01")], (1,))[1].status == "PASS"


def test_check1_tuesday_after_0830_needs_todays_line() -> None:
    assert run_checks(et(2026, 12, 1, 9, 0), [line("2026-11-30")], (1,))[1].status == "FAIL"


def test_check1_empty_log_fails() -> None:
    assert run_checks(et(2026, 12, 2), [], (1,))[1].status == "FAIL"


# ---- check 2 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("outcome", ["error", "outage", "budget", "failed_checks", "render_error"])
def test_check2_bad_outcomes_fail(outcome: str) -> None:
    assert run_checks(et(2026, 12, 2), [line("2026-12-02", outcome)], (2,))[2].status == "FAIL"


@pytest.mark.parametrize("outcome", ["brief", "screen_empty", "all_rejected", "rerender"])
def test_check2_good_outcomes_pass(outcome: str) -> None:
    assert run_checks(et(2026, 12, 2), [line("2026-12-02", outcome)], (2,))[2].status == "PASS"


# ---- check 3 ------------------------------------------------------------------------------------------------

def test_check3_names_the_missing_date() -> None:
    days = selfcheck.last_weekdays(dt.date(2026, 12, 2), 10)
    runs = [line(d.isoformat()) for d in days if d != dt.date(2026, 11, 24)]
    c = run_checks(et(2026, 12, 2), runs, (3,))[3]
    assert c.status == "FAIL" and "2026-11-24" in c.text


def test_check3_a_log_whose_only_line_is_today_passes() -> None:
    assert run_checks(et(2026, 12, 2), [line("2026-12-02")], (3,))[3].status == "PASS"


def test_check3_complete_ten_weekdays_pass() -> None:
    runs = [line(d.isoformat()) for d in selfcheck.last_weekdays(dt.date(2026, 12, 2), 10)]
    assert run_checks(et(2026, 12, 2), runs, (3,))[3].status == "PASS"


# ---- check 4, 5, 6 --------------------------------------------------------------------------------------------

def test_check4_old_lock_fails_and_fresh_lock_passes(tmp_path: Path) -> None:
    lock = tmp_path / "run.lock"
    lock.write_text("123", encoding="utf-8")
    assert run_checks(et(2026, 12, 2), [], (4,), lock_path=lock)[4].status == "PASS"
    old = time.time() - 3 * 3600
    os.utime(lock, (old, old))
    assert run_checks(et(2026, 12, 2), [], (4,), lock_path=lock)[4].status == "FAIL"
    assert run_checks(et(2026, 12, 2), [], (4,), lock_path=tmp_path / "none.lock")[4].status == "PASS"


def test_check5_calls_and_spend_within_caps() -> None:
    # The mechanics at small caps (the real caps are a far-off runaway guard).
    cfg = dataclasses.replace(CFG, llm_daily_cost_cap_usd=0.50, llm_daily_call_cap=4)

    def check5(calls: list[dict]) -> str:
        return {c.num: c for c in selfcheck.evaluate(et(2026, 12, 2), [line("2026-12-02")], calls, cfg, include=(5,))}[5].status

    ok = [{"run_date": "2026-12-02", "total_cost_usd": 0.1} for _ in range(4)]
    assert check5(ok) == "PASS"
    assert check5(ok + [{"run_date": "2026-12-02", "total_cost_usd": 0.01}]) == "FAIL"
    assert check5([{"run_date": "2026-12-02", "total_cost_usd": 0.3}, {"run_date": "2026-12-02", "total_cost_usd": 0.3}]) == "FAIL"


def test_check6_funnel_below_half_fails() -> None:
    assert run_checks(et(2026, 12, 2), [line("2026-12-02", with_bars=40)], (6,))[6].status == "FAIL"
    assert run_checks(et(2026, 12, 2), [line("2026-12-02", with_bars=50)], (6,))[6].status == "PASS"


# ---- check 7 ------------------------------------------------------------------------------------------------

def _dry(outcomes: list[str]) -> list[dict]:
    days = selfcheck.last_weekdays(dt.date(2026, 12, 2), len(outcomes))
    return [line(d.isoformat(), o) for d, o in zip(days, outcomes)]


def test_check7_five_all_rejected_fail() -> None:
    assert run_checks(et(2026, 12, 2), _dry(["all_rejected"] * 5), (7,))[7].status == "FAIL"
    assert run_checks(et(2026, 12, 2), _dry(["screen_empty"] * 5), (7,))[7].status == "FAIL"


def test_check7_four_plus_one_brief_pass() -> None:
    assert run_checks(et(2026, 12, 2), _dry(["all_rejected"] * 4 + ["brief"]), (7,))[7].status == "PASS"
    assert run_checks(et(2026, 12, 2), _dry(["all_rejected"] * 4), (7,))[7].status == "PASS"


def test_check7_killed_finalizing_row_does_not_hide_a_dry_streak() -> None:
    runs = _dry(["all_rejected"] * 6)
    runs[-1] = {**runs[-1], "outcome": "error", "finalizing": True}  # killed while writing its page
    assert run_checks(et(2026, 12, 2), runs, (7,))[7].status == "FAIL"


def test_check7_dry_runs_key_is_wired() -> None:
    import dataclasses

    cfg3 = dataclasses.replace(CFG, selfcheck_dry_runs=3)
    out = selfcheck.evaluate(et(2026, 12, 2), _dry(["all_rejected"] * 3), [], cfg3, include=(7,))
    assert out[0].status == "FAIL"


# ---- check 8 ------------------------------------------------------------------------------------------------

def test_check8_price_anomaly_names_its_ticker(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "l.db")
    d = weekdays_after(RUN, 6)
    series = {"SPLT": [bar("2026-09-30", 50.0, 51.0, 49.0, 50.0), bar(RUN, 50.0)] + flat_then_close(d, 50.0, 51.0), "IWM": iwm_series(d, 200.0, 200.0)}
    led.record_signal(sig("SPLT", ref_date="2026-09-30"))
    led.grade_all(fetcher_for(series), dt.date(2026, 10, 10), cfg=CFG)
    c = run_checks(et(2026, 10, 12), [line("2026-10-12")], (8,), ledger=led)[8]
    assert c.status == "FAIL" and "SPLT" in c.text


def test_check8_overdue_pending_and_failed_grade_run(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "l.db")
    led.record_signal(sig("OLD"))  # never graded, bucket 1 horizon 5 days
    c = run_checks(et(2026, 12, 2), [line("2026-12-02")], (8,), ledger=led)[8]
    assert c.status == "FAIL" and "OLD" in c.text
    clean = SignalLedger(tmp_path / "clean.db")
    assert run_checks(et(2026, 12, 2), [line("2026-12-02")], (8,), ledger=clean)[8].status == "PASS"
    bad = run_checks(et(2026, 12, 2), [line("2026-12-02", grade_ok=False)], (8,), ledger=clean)[8]
    assert bad.status == "FAIL" and "Grades were not updated today." in bad.text


# ---- check 9 ------------------------------------------------------------------------------------------------

def test_check9_differing_life_os_and_local_index_fail(tmp_path: Path) -> None:
    home, local = tmp_path / "home", tmp_path / "reports"
    (home / "equity").mkdir(parents=True)
    local.mkdir()
    (home / "equity" / "index.html").write_text("a", encoding="utf-8")
    (local / "index.html").write_text("b", encoding="utf-8")
    kw = dict(life_index=home / "equity" / "index.html", local_index=local / "index.html")
    assert run_checks(et(2026, 12, 2), [], (9,), **kw)[9].status == "FAIL"
    (local / "index.html").write_text("a", encoding="utf-8")
    assert run_checks(et(2026, 12, 2), [], (9,), **kw)[9].status == "PASS"


def test_check9_is_info_when_there_is_no_life_os_folder(tmp_path: Path) -> None:
    kw = dict(life_index=tmp_path / "nohome" / "equity" / "index.html", local_index=tmp_path / "index.html")
    assert run_checks(et(2026, 12, 2), [], (9,), **kw)[9].status == "INFO"


def test_check10_is_info_without_a_probe() -> None:
    assert run_checks(et(2026, 12, 2), [], (10,))[10].status == "INFO"


def test_weekday_words_cover_every_outcome() -> None:
    runs = [line("2026-12-01", "outage"), line("2026-12-02", "brief"), line("2026-12-02", "rerender")]
    words = dict(selfcheck.weekday_words(runs, dt.date(2026, 12, 3), 3))
    assert words["2026-12-01"] == "no data" and words["2026-12-02"] == "brief" and words["2026-12-03"] == "missed"


# ---- driver ---------------------------------------------------------------------------------------------------

def test_failing_screen_command_gives_the_stopped_at_screen_page(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run(FAKE_SCREEN_EXIT="1")
    assert r.returncode == 4
    assert "Today's run stopped at screen (2026-12-02), so there's no brief today." in w.page()
    assert w.count("signals") == 0 and w.fake_calls() == 0 and w.jsonl("llm_calls.jsonl") == []
    lines = w.jsonl("runs.jsonl")
    assert len(lines) == 1 and lines[0]["outcome"] == "error" and lines[0]["failed_step"] == "screen" and lines[0]["exit_code"] == 4
    assert (w.home / "equity" / "index.html").read_bytes() == (w.reports / "index.html").read_bytes()


def test_page_shows_checks_status_strip_and_stale_banner_hook(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    page = w.page()
    assert 'data-run-date="2026-12-02"' in page and 'id="stale-banner"' in page and " hidden>" in page
    assert "Checks: all passing" in page
    assert "Built " in page and "stocks priced" in page and "passed the screen" in page and "written up" in page
    assert "2 written up" in page and "4 calls" in page


def test_a_failing_check_shows_its_sentence_on_the_page(tmp_path: Path) -> None:
    w = Env(tmp_path)
    old = [{"run_date": "2026-11-25", "outcome": "brief", "exit_code": 0, "universe": 100, "with_bars": 95, "grade_ok": True}]
    (w.data / "runs.jsonl").write_text("\n".join(__import__("json").dumps(x) for x in old) + "\n", encoding="utf-8")
    assert w.run().returncode == 0
    page = w.page()
    assert "Checks:" in page and "Checks: all passing" not in page
    assert "No run line for 2026-11-26" in page


def test_run_daily_check_prints_lines_and_exits_0_after_a_good_run(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    before = {p.name: p.stat().st_mtime_ns for p in w.data.iterdir()}
    r = w.run("--check")
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    assert len(lines) == 10 and all(x.startswith(("PASS", "INFO")) for x in lines)
    assert {p.name: p.stat().st_mtime_ns for p in w.data.iterdir()} == before  # read-only


def test_run_daily_check_fails_with_a_sentence_and_exit_1(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    r = w.run("--check", EP_TODAY="2026-12-09")  # a week later, nothing ran since
    assert r.returncode == 1
    assert any(x.startswith("FAIL ") for x in r.stdout.splitlines())
