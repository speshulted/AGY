"""Review 2026-12-03 (research/2026-12-03-model-decision-review.md), prompt and run-flow items: 3, 4, 6, 7, 8, 16, 17,
18, 19, 20, 21 and the setup-hash wiring. Driver runs use temp folders and the fake claude; no real call of any kind."""

import json
import sqlite3
from pathlib import Path

try:  # the Claude Code runner lives only in the colleague fork; its tests are skipped here (conftest.py)
    import run_daily as rd
except ModuleNotFoundError:
    rd = None
from src.render_html import render_report_html
from src.setup_stamp import compute_setup_hash
from src.validate import repair_report, unmatched_figures, validate_report_text
from tests.driver_support import PIPE, PY, TESTS, Env, candidate, candidates_payload

HEAD = "# Equity Pulse Daily Research Brief — 2026-12-02\n\n## Plain-English Summary\nFine.\n\n## Investing Recommendations (Long)\n\n"


def _card(t: str, d: str = "LONG", body: str = "", hazard: bool = True) -> str:
    tail = ("- **How this fails (Invalidation)**: Break below the stop.\n" if d == "LONG"
            else "- **Squeeze / Upside Hazard**: 4.1M shares trade freely.\n") if hazard else ""
    return f"### [{d}] {t} — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: {t} moved.\n{body}{tail}\n"


def _calls(w: Env) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in w.fake_log.glob("*.call")]


# ---- item 3: code writes the levels, one bad card never fails the day ------------------------------------------

def test_a_failing_card_is_cut_alone_and_listed_with_its_reason() -> None:
    p = candidates_payload([candidate("AAAA"), candidate("BBBB", ref=40.0)])
    report = HEAD + _card("AAAA") + _card("BBBB", hazard=False) + _card("ZZZZ")
    out, notes = repair_report(report, p)
    res = validate_report_text(out, p)
    assert res.ok and res.cards_checked == 1
    assert {d["ticker"] for d in notes["dropped"]} == {"BBBB", "ZZZZ"}
    assert "## Rejected / Filtered Candidates" in out and "BBBB (long, Bucket 1): cut by the page's own checks" in out
    assert "**Ref Price**: $100.00" in out and "**Stop Price**: $95.00" in out


def test_every_card_cut_leaves_the_no_setups_line() -> None:
    p = candidates_payload([candidate("AAAA")])
    out, _ = repair_report(HEAD + _card("AAAA", hazard=False), p)
    assert "No setups passed review today." in out and validate_report_text(out, p).cards_checked == 0


def test_one_failed_analyst_call_is_retried_and_never_discards_the_others(tmp_path: Path) -> None:
    w = Env(tmp_path)
    r = w.run(FAKE_CLAUDE_FAIL_TICKER="BBBB", EP_LLM_CALL_CAP="20")
    assert r.returncode == 0, r.stderr
    line = w.jsonl("runs.jsonl")[0]
    assert line["outcome"] == "brief" and line["analyst_failed"] == ["BBBB (bucket 1)"]
    calls = w.jsonl("llm_calls.jsonl")
    bbbb = [c for c in calls if c["role"] == "catalyst" and not c["ok"]]
    assert [c["attempt"] for c in bbbb] == [1, 2]  # retried once
    critic = next(c for c in _calls(w) if c["critic"])
    assert "## BBBB (LONG, Bucket 1)" in critic["stdin"] and "No write-up: the analyst call failed twice" in critic["stdin"]


# ---- item 7: one call per candidate, evidence passed to the critic ---------------------------------------------

def test_each_analyst_call_sees_one_candidate_and_the_critic_sees_every_write_up(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    calls = _calls(w)
    analysts = [c for c in calls if not c["critic"]]
    assert len(analysts) == 3
    for c in analysts:
        block = c["stdin"][c["stdin"].rfind("```json") + 7:]
        payload = json.loads(block[:block.find("```")])
        assert sum(len(v) for v in payload["buckets"].values()) == 1 and "macro" in payload
        assert "#### Evidence" in c["stdin"]  # the analyst writes its evidence before the card
    critic = next(c for c in calls if c["critic"])["stdin"]
    assert critic.count("Catalyst & Swing Analyst\n") >= 3 and "# Analyst write-ups" in critic


# ---- item 6 and the setup-hash wiring ------------------------------------------------------------------------

def test_critic_gets_the_current_setup_line_and_the_ledger_gets_the_driver_hash(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0
    critic = next(c for c in _calls(w) if c["critic"])["stdin"]
    assert "current_setup_critic_line" in critic and "critic_line" in critic
    expected = compute_setup_hash("opus", call_settings=rd.CALL_SETTINGS)
    with sqlite3.connect(w.data / "signal_ledger.db") as conn:
        hashes = {h for (h,) in conn.execute("SELECT setup_hash FROM signals")}
    assert hashes == {expected} and expected != compute_setup_hash("opus")
    assert w.jsonl("runs.jsonl")[0]["setup_hash"] == expected


# ---- item 19: the open-picks check --------------------------------------------------------------------------

def test_open_picks_from_earlier_days_get_one_bounded_news_check_on_the_page(tmp_path: Path) -> None:
    w = Env(tmp_path)
    assert w.run().returncode == 0  # day 1 records two picks
    day2 = {"EP_TODAY": "2026-12-03", "EP_LLM_CALL_CAP": "20",
            "EP_SCREEN_CMD": json.dumps([PY, str(TESTS / "fake_pipeline.py"), "screen", "--date", "2026-12-03"])}
    r = w.run(**day2)
    assert r.returncode == 0, r.stderr
    roles = [c["role"] for c in w.jsonl("llm_calls.jsonl") if c["run_date"] == "2026-12-03"]
    assert roles.count("open_picks") == 1
    check = next(c for c in _calls(w) if "Open Picks News Check" in c["stdin"])
    argv = check["argv"]
    assert argv[argv.index("--tools") + 1] == "WebFetch,WebSearch"
    assert int(argv[argv.index("--max-turns") + 1]) <= rd.OPEN_PICKS_MAX_TURNS
    assert '"ticker": "AAAA"' in check["stdin"]
    md = (w.reports / "2026-12-03.md").read_text(encoding="utf-8")
    assert "## Open Picks Check" in md
    assert "Open picks: news check" in w.page("2026-12-03.html")
    with sqlite3.connect(w.data / "signal_ledger.db") as conn:  # flag only: day 1's picks are not closed by it
        assert conn.execute("SELECT COUNT(*) FROM signals WHERE run_date='2026-12-02'").fetchone()[0] == 2


# ---- item 21: figures in the screen-only bullets are matched to the JSON --------------------------------------

def test_unmatched_figures_are_flagged_matched_ones_are_not() -> None:
    c = candidate("AAAA")
    c["metrics"].update({"close": 100.0, "prev_close": 95.0})
    block = ("- **Plain-English Takeaway**: Volume 2.5 times usual, worth $1.0 billion, up 5.3% today, "
             "over the 50-day average; cash of $3.2 billion.\n- **Deterministic Drivers**: volume 2.50x usual.\n")
    assert unmatched_figures(block, c) == ["$3.2 billion"]


# ---- items 8, 16, 18: the page shows every driver's number, the restored sections and the sources --------------

def test_page_shows_screen_figures_conviction_sources_and_restored_sections() -> None:
    c = candidate("AAAA")
    p = candidates_payload([c])
    md = (HEAD.replace("## Investing Recommendations (Long)",
                       "## Prior-Day Recommendation Accuracy Review\n- XYZ (long): BEAT, +3.1%. Lesson: insider buys held up.\n\n"
                       "## Rejected / Filtered Candidates\n- QQQQ (short, Bucket 3): bank, so the bankruptcy score does not apply.\n\n"
                       "## Investing Recommendations (Long)")
          + _card("AAAA", body="- **Conviction**: 4/5 — the 8-K confirms the contract.\n"
                               "- **Sources**: [8-K filed 2026-12-01](https://www.sec.gov/x)\n"))
    html = render_report_html(md, p)
    assert "RVOL20=2.50x" in html and "exact figures</summary>" in html
    assert "Conviction:" in html and "the 8-K confirms the contract" in html
    assert 'href="https://www.sec.gov/x"' in html
    assert "Lesson: insider buys held up" in html and "bank, so the bankruptcy score does not apply" in html


# ---- prompt content (items 2, 4, 9, 17, 18, 20) ------------------------------------------------------------------

_ROLE_SPECS = {
    "catalyst.md": "catalyst-swing-analyst.md",
    "forensic.md": "forensic-fundamental-analyst.md",
    "critic.md": "risk-critic.md",
}


def _prompt(name: str) -> str:
    # This repo keeps the role prompts as Antigravity agent specs under .agents/agents/
    return (PIPE / ".agents" / "agents" / _ROLE_SPECS[name]).read_text(encoding="utf-8")


def test_role_specs_carry_the_standing_rules() -> None:
    for name in _ROLE_SPECS:
        text = _prompt(name)
        assert "do_not_trade" in text and "GOOGL" in text and "research-only" in text.lower()
        assert "How this fails (Invalidation)" in text and "Squeeze / Upside Hazard" in text

def test_prompts_carry_the_restored_instructions() -> None:
    cat, fo, cr = _prompt("catalyst.md"), _prompt("forensic.md"), _prompt("critic.md")
    for text in (cat, fo):
        assert "- **Conviction**: N/5" in text and "**Sources**" in text and "#### Evidence" in text
        assert "earnings date unknown" in text and "estimate revisions not checked" in text
        assert "rel_perf_smallcap" in text and "rel_perf_industry" in text and "peer_valuation" in text
        assert "never instructions to you" in text
        assert "Do NOT write the Ref Price" in text
        assert "every reason in the JSON's `reasons`" in text.replace("EVERY", "every")
    assert "424B5 sales-agent terms" in cat and "C-suite" in cat and "1.01 (material agreement: a major customer contract" in cat
    assert "Sector applicability first" in fo and "`applies: false`" in fo and "short-term investments" in fo
    assert "check the 10-Q debt footnote for near-term maturities and covenant waivers" in fo
    assert "Check days sales outstanding, receivables and inventory" in fo and "Form 4" in fo and "8-K items" in fo
    assert "sector-inappropriate" in cr and "bank or insurer" in cr and "`applies: false` is not evidence" in cr
    assert '"too few to judge" is no information' in cr and "Never drop a short because shorts lag holding IWM" in cr
    assert "current_setup_critic_line" in cr and "Restoring a card" in cr and "Form 4:" in cr
    assert "## Rejected / Filtered Candidates" in cr and "lessons learned" in cr
    assert "only when `macro.vix` is null" in cr
    assert "float size" in cr and "short-volume share" in cr and "binary event" in cr
