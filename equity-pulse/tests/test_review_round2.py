"""Review of fea45c1..HEAD (2026-12-03), findings 1-10. Driver runs use temp folders and the fake claude only."""

import datetime as dt
import json
from pathlib import Path

import pandas as pd

from src.cli import _bars_from_download
from src.enrich import closes_from_history
from src.ledger.store import SignalLedger, _short_market_verdict
from src.validate import repair_report, unmatched_figures, validate_report_text
from tests.driver_support import Env, candidate, candidates_payload

MIDDAY = dt.datetime(2026, 12, 3, 16, 0, tzinfo=dt.timezone.utc)  # 11:00 New York, a Thursday


def _calls(w: Env) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in w.fake_log.glob("*.call")]


# 1. a failed critic no longer loses the day: the analysts' cards are published, marked, and recorded
def test_critic_failing_twice_publishes_the_analysts_cards_marked_not_reviewed(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run(FAKE_CLAUDE_ANALYST_CARDS="1", FAKE_CLAUDE_CRITIC_FAIL="1", EP_LLM_CALL_CAP="20")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert line["outcome"] == "brief" and line["critic_skipped"] is True and line["cards"] == 3
    assert [c["role"] for c in w.jsonl("llm_calls.jsonl")].count("critic") == 2  # retried once
    md = (w.reports / "2026-12-02.md").read_text(encoding="utf-8")
    assert md.count("Not reviewed by the critic today") == 3 and "**Ref Price**: $100.00" in md
    assert w.count("signals") == 3
    assert "The final review didn't finish today" in w.page()


def test_critic_timeout_is_sized_for_a_full_day() -> None:
    import run_daily as rd

    assert rd.CRITIC_TIMEOUT == 25 * 60 < rd.RUN_DEADLINE


# 2. the critic is reserved before any analyst runs; only as many candidates as fit get write-ups
def test_budget_reserves_the_critic_and_writes_up_the_highest_scores_that_fit(tmp_path: Path) -> None:
    items = [dict(candidate("AAAA"), score=90.0), dict(candidate("BBBB", ref=40.0), score=70.0),
             dict(candidate("CCCC", ref=30.0), score=80.0)]
    w = Env(tmp_path, items=items)
    # no price sample: 0.10 a call; $0.35 fits 3 calls = 2 analysts + the reserved critic
    r = w.run(EP_LLM_COST_CAP_USD="0.35", EP_LLM_CALL_CAP="20")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert line["outcome"] == "brief" and line["over_budget"] == ["BBBB (bucket 1)"]
    roles = [c["role"] for c in w.jsonl("llm_calls.jsonl")]
    assert roles.count("catalyst") == 2 and roles.count("critic") == 1
    analysts = [c["stdin"] for c in _calls(w) if not c["critic"]]
    assert not any('"ticker": "BBBB"' in s for s in analysts)
    md = (w.reports / "2026-12-02.md").read_text(encoding="utf-8")
    assert "BBBB (Bucket 1): not written up: over today's write-up budget" in md


# 3. the open-picks check rotates: the longest-unchecked go first
def test_open_picks_rotate_longest_unchecked_first(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0  # records AAAA and BBBB on 2026-12-02
    led = SignalLedger(w.data / "signal_ledger.db")
    first = led.open_picks("2026-12-03", limit=1)
    assert len(first) == 1 and first[0]["last_checked"] is None
    led.mark_picks_checked([first[0]["id"]], "2026-12-03")
    second = led.open_picks("2026-12-04", limit=1)
    assert second[0]["id"] != first[0]["id"]
    led.mark_picks_checked([second[0]["id"]], "2026-12-04")
    assert led.open_picks("2026-12-05", limit=1)[0]["id"] == first[0]["id"]  # its check is now the oldest


# 4. retry runs never grade or measure on today's unfinished bar
def test_grading_bars_and_rel_perf_closes_drop_the_in_progress_bar() -> None:
    idx = pd.to_datetime(["2026-12-01", "2026-12-02", "2026-12-03"])
    df = pd.DataFrame({"Open": [1.0, 2.0, 3.0], "High": [1.0, 2.0, 3.0], "Low": [1.0, 2.0, 3.0],
                       "Close": [1.0, 2.0, 3.0], "Adj Close": [1.0, 2.0, 3.0], "Volume": [10.0, 10.0, 10.0]}, index=idx)
    assert [b["date"] for b in _bars_from_download(df, MIDDAY)] == ["2026-12-01", "2026-12-02"]
    after_close = dt.datetime(2026, 12, 3, 22, 0, tzinfo=dt.timezone.utc)
    assert len(_bars_from_download(df, after_close)) == 3
    assert [d for d, _ in closes_from_history(df, MIDDAY)] == ["2026-12-01", "2026-12-02"]


# 5. the critic sees only the critic lines and Ted's 30-day figures; shorts get a market verdict in the prior-day review
def test_critic_scorecard_is_the_critic_lines_only(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    critic = next(c for c in _calls(w) if c["critic"])["stdin"]
    js = critic[critic.rfind("```json") + 7:]
    payload = json.loads(js[:js.find("```")])
    # Since the re-read (finding 6): the full scorecard stays; only the short-vs-IWM figures are removed.
    for entry in payload["scorecard"]["buckets"].values():
        assert "critic_line" in entry and "current_setup_critic_line" in entry
        for kept in ("n_closed", "too_few", "no_entry", "data_gap", "screen_alone", "short_note", "long", "short"):
            assert kept in entry
        assert not {"pct_beat", "n_beat", "mean_excess"} & set(entry) and "mean" not in entry["short"]
        assert set(entry["current_setup"]) <= {"since", "since_text"}
    assert "ted_30d" in payload["scorecard"] and "by_conviction" in payload["scorecard"]


def test_short_prior_day_verdict_is_against_the_market() -> None:
    assert _short_market_verdict({"direction": "LONG", "market_rel_after_cost": 0.02}) == {}
    assert _short_market_verdict({"direction": "SHORT", "market_rel_after_cost": 0.02}) == {
        "verdict_vs_market": "FELL_MORE", "vs_market_pct": 2.0}
    assert _short_market_verdict({"direction": "SHORT", "market_rel_after_cost": None})["verdict_vs_market"] == "PENDING"


# 6. a price in the prose is never read as a level
def test_a_target_quoted_in_the_takeaway_does_not_cut_the_card() -> None:
    p = candidates_payload([candidate("AAAA")])
    md = ("# B\n\n## Investing Recommendations (Long)\n\n### [LONG] AAAA — Bucket 1 (1-5d)\n"
          "- **Plain-English Takeaway**: Wall Street's analysts' price target: $20, far below today's price.\n"
          "- **How this fails (Invalidation)**: Break below the stop.\n")
    out, notes = repair_report(md, p)
    res = validate_report_text(out, p)
    assert res.ok and not notes["dropped"] and res.parsed_signals[0]["target_price"] == 112.0


# 7. the options bullet's figures are screen data and are checked
def test_options_bullet_figures_are_checked() -> None:
    c = dict(candidate("AAAA"), options_flow={"has_options": True, "atm_iv": 0.452, "put_call_volume_ratio": 0.8})
    block = "- **Options Flow & Chain**: puts per call 0.80, expected yearly swing 45.2%, spread 9.9%.\n"
    assert unmatched_figures(block, c) == ["9.9%"]


# 8. the enrichment time cut is on the run line and the page
def test_enrichment_time_cut_is_recorded_and_shown(tmp_path: Path) -> None:
    w = Env(tmp_path)
    stats = {"universe_scanned": 100, "pass1_ohlcv_loaded": 95, "iwm_as_of": "2026-12-01", "pass2_seconds": 901.2,
             "pass2_cut_by_time_budget": 37, "ingested_tickers": 163}
    assert w.run(FAKE_INGEST_JSON=json.dumps(stats)).returncode == 0
    line = w.jsonl("runs.jsonl")[0]
    assert (line["pass2_seconds"], line["pass2_cut_by_time_budget"], line["pass2_enriched"]) == (901.2, 37, 163)
    assert "enrichment ran out of time: 163 stocks got filings and fundamentals, 37 lower-ranked did not" in w.page()


def test_enrichment_floor_is_120() -> None:
    import src.cli as cli

    assert cli.PASS2_MIN_ENRICH == 120


# 10. Ted's 20-day alpha starts the index on the stock's own start day; the screen's ref price is recorded
def test_alpha_uses_the_same_start_day_for_stock_and_index() -> None:
    days = [f"2026-11-{d:02d}" for d in range(1, 31)] + [f"2026-12-{d:02d}" for d in range(1, 10)]
    sig = {"direction": "LONG", "ref_price": 100.0, "ref_date": "2026-11-01", "run_date": "2026-11-02"}
    stock = [{"date": d, "open": 100.0, "high": 110.0, "low": 100.0, "close": 110.0} for d in days]
    index = [{"date": d, "close": 100.0 if d == "2026-11-01" else (105.0 if d == "2026-11-02" else 110.0)} for d in days]
    out = SignalLedger._legacy_fields(sig, stock, {}, index, None)
    assert out["ret_20d"] == 0.1 and out["alpha_iwm_20d"] == 0.0


def test_recorded_ref_price_is_the_screens_unrounded() -> None:
    c = dict(candidate("AAAA"), ref_price=100.004)
    out, _ = repair_report("# B\n\n### [LONG] AAAA — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: x.\n"
                           "- **How this fails (Invalidation)**: y.\n", candidates_payload([c]))
    assert validate_report_text(out, candidates_payload([c])).parsed_signals[0]["ref_price"] == 100.004
