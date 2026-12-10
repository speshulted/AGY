"""Re-read of e7371f8..HEAD (2026-12-03), findings 1-7. Driver runs use temp folders and the fake claude only."""

import json
import sqlite3
import time
from pathlib import Path

try:  # the Claude Code runner lives only in the colleague fork; its tests are skipped here (conftest.py)
    import run_daily as rd
except ModuleNotFoundError:
    rd = None
from src.ledger.store import SignalLedger
from tests.driver_support import Env, candidate


def _sql(w: Env, q: str) -> list[tuple]:
    with sqlite3.connect(w.data / "signal_ledger.db") as conn:
        return list(conn.execute(q))


# 1. A slow critic: attempt 1 runs into the time it must leave for publishing; no attempt 2; the analysts' cards
# are still published before the deadline (the 40 / 65 / 83-minute timeline, scaled to seconds).
def test_a_critic_that_times_out_still_leaves_time_to_publish_the_analysts_cards(tmp_path: Path) -> None:
    w = Env(tmp_path)
    t0 = time.monotonic()
    r = w.run(FAKE_CLAUDE_ANALYST_CARDS="1", FAKE_CLAUDE_MODE="hang_critic", EP_LLM_CALL_CAP="20",
              EP_RUN_DEADLINE_SECONDS="45", EP_RUN_RESERVE_SECONDS="4", EP_FALLBACK_RESERVE_SECONDS="15")
    assert time.monotonic() - t0 < 60
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert line["outcome"] == "brief" and line["critic_skipped"] is True and line["cards"] == 3
    assert [c["role"] for c in w.jsonl("llm_calls.jsonl")].count("critic") == 1  # a timed-out critic is not retried
    assert line["stage_seconds"]["critic"] < 45 - 4 - 15
    assert w.count("signals") == 3


# 2. cold-start prices per kind of call, and real spend checked before each call with the critic kept
def test_cold_start_prices_keep_the_cap_when_no_call_is_logged_under_the_setup(tmp_path: Path) -> None:
    w = Env(tmp_path)
    # analyst $1.00, critic $2.00: at $3.50 one write-up fits beside the critic, not two
    r = w.run(EP_COLD_ESTIMATE_USD="", EP_LLM_COST_CAP_USD="3.50", EP_LLM_CALL_CAP="20")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert len(line["over_budget"]) == 2
    roles = [c["role"] for c in w.jsonl("llm_calls.jsonl")]
    assert roles.count("catalyst") == 1 and roles.count("critic") == 1
    assert {c["estimate_usd"] for c in w.jsonl("llm_calls.jsonl") if c["role"] == "catalyst"} == {1.0}
    assert rd.COLD_ESTIMATE_USD == {"analyst": 1.00, "critic": 2.00, "open_picks": 1.00}


def test_real_spend_stops_a_later_write_up_and_the_critic_still_runs(tmp_path: Path) -> None:
    items = [dict(candidate("AAAA"), score=90.0), dict(candidate("BBBB", ref=40.0), score=80.0),
             dict(candidate("CCCC", ref=30.0), score=70.0)]
    w = Env(tmp_path, items=items)
    # priced at $0.10 a call, all three plus the critic fit $0.50; each call really costs $0.30, so after two
    # the third no longer fits beside the critic's reserved $0.10
    r = w.run(FAKE_CLAUDE_COST="0.30", EP_ANALYST_WORKERS="1", EP_LLM_CALL_CAP="20")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert line["outcome"] == "brief" and line["over_budget"] == ["CCCC (bucket 1)"]
    roles = [c["role"] for c in w.jsonl("llm_calls.jsonl")]
    assert roles.count("catalyst") == 2 and roles.count("critic") == 1


def test_calls_in_flight_count_against_the_caps(tmp_path: Path) -> None:
    drv = rd.Driver("2026-12-02", smoke=False)  # writes nothing until a call; the log is pointed at tmp below
    drv.calls_path = tmp_path / "llm_calls.jsonl"
    cap = drv.cfg.llm_daily_cost_cap_usd
    assert drv.claim(cap * 0.6)
    assert not drv.claim(cap * 0.6)  # the first call, still running, is counted
    assert drv._inflight_n == 1


# 3 and 4. the fallback's picks carry the exact model ID and critic_reviewed = 0; the page shows the mark, and a
# re-render keeps the banner
def test_fallback_picks_keep_the_model_id_are_marked_unreviewed_and_the_rerender_keeps_the_banner(tmp_path: Path) -> None:
    w = Env(tmp_path)
    env = {"FAKE_CLAUDE_ANALYST_CARDS": "1", "FAKE_CLAUDE_CRITIC_FAIL": "1", "EP_LLM_CALL_CAP": "20"}
    assert w.run(**env).returncode == 0
    assert {m for (m,) in _sql(w, "SELECT model_id FROM signals")} == {"claude-sonnet-fake-1"}
    assert w.jsonl("runs.jsonl")[0]["model_id"] == "claude-sonnet-fake-1"
    assert {v for (v,) in _sql(w, "SELECT critic_reviewed FROM signals")} == {0}
    setups = w.jsonl("setups.jsonl")
    assert [s["model_id"] for s in setups] == ["claude-sonnet-fake-1"]
    page = w.page()
    assert "Review:" in page and "Not reviewed by the critic today" in page
    assert w.run(**env).returncode == 0  # same day: re-render only
    assert w.jsonl("runs.jsonl")[-1]["outcome"] == "rerender"
    assert "The final review didn't finish today" in w.page()


def test_reviewed_picks_are_marked_reviewed_and_the_scorecard_splits_by_review(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    assert {v for (v,) in _sql(w, "SELECT critic_reviewed FROM signals")} == {1}
    sc = SignalLedger(w.data / "signal_ledger.db").get_scorecard(__import__("datetime").date(2026, 12, 2))
    assert "by_review" in sc


def test_critic_reviewed_migration_is_additive_and_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:  # a ledger from before the column existed
        conn.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT NOT NULL, "
                     "ticker TEXT NOT NULL, direction TEXT NOT NULL, bucket INTEGER NOT NULL, market_cap REAL, "
                     "ref_price REAL NOT NULL, entry_low REAL NOT NULL, entry_high REAL NOT NULL, "
                     "stop_price REAL NOT NULL, target_price REAL NOT NULL, reward_risk_ratio REAL NOT NULL, "
                     "conviction INTEGER, catalyst_summary TEXT DEFAULT '', sec_urls_json TEXT DEFAULT '[]', "
                     "critic_warnings TEXT DEFAULT '')")
        conn.execute("INSERT INTO signals (run_date, ticker, direction, bucket, ref_price, entry_low, entry_high, "
                     "stop_price, target_price, reward_risk_ratio) VALUES ('2026-11-30','OLD','LONG',1,1,1,1,1,1,2)")
    SignalLedger(db)
    SignalLedger(db)
    with sqlite3.connect(db) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(signals)")]
        assert cols.count("critic_reviewed") == 1
        assert conn.execute("SELECT ticker, critic_reviewed FROM signals").fetchall() == [("OLD", None)]


# 6. the critic's hold-back follows how many write-ups it will review
def test_critic_time_kept_back_scales_with_the_write_ups(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    # 3 write-ups: the critic is timed at its 10-minute floor, not the 25-minute cap
    assert rd.stage_timeout("critic", [], 3) == 600 < rd.CRITIC_TIMEOUT
    critic = next(json.loads(p.read_text(encoding="utf-8")) for p in w.fake_log.glob("*.call")
                  if json.loads(p.read_text(encoding="utf-8"))["critic"])
    assert "n_closed" in critic["stdin"] and "screen_alone" in critic["stdin"] and '"pct_beat"' not in critic["stdin"]
