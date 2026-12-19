"""Grading and ledger fixes from research/2026-12-03-model-decision-review.md, items 4, 6, 11, 12, 13, 14, 22,
plus Ted's 20-day alpha vs SPY. Hermetic: fake bars, temp databases, no network."""

import dataclasses
import datetime as dt
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.ledger.store import SignalLedger, cost_per_side_for, derive_triggers, signal_context
from src.render_html import render_report_html
from src.validate import parse_conviction, validate_report_text
from tests.test_ledger import CFG, RUN, bar, fetcher_for, flat_then_close, grade_row, iwm_series, run_one, sig, weekdays_after

AS_OF = dt.date(2027, 6, 30)


# ---- item 22: splits and price_anomaly ---------------------------------------------------------------------------

def test_five_for_four_split_does_not_fake_a_stop_out(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)  # bucket 1 closes on the 5th session
    # Pre-split $100 stock, stop $92. The feed shows every bar split-adjusted (/1.25), so the ref close reads $80.
    pre = [bar("2026-09-30", 80.0, 80.5, 79.5, 80.0), bar(RUN, 80.0)]
    after = flat_then_close(d, 80.4, 84.0, pad=0.2)
    after[1]["split"] = 1.25  # the 5-for-4 split's ex-date falls after the ref date
    series = {"SPL": pre + after, "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g = run_one(tmp_path, sig("SPL", ref_date="2026-09-30", stop=92.0), series)
    assert g["grade_flag"] is None
    assert g["verdict"] == "BEAT" and g["split_factor"] == pytest.approx(1.25)
    assert g["entry_in_zone"] == 1  # $80.40 is inside the rescaled $79.20-$80.80 zone
    # Without the split record the same bars stop the pick out on day one.
    for b in after:
        b.pop("split", None)
    _, _, g2 = run_one(tmp_path, sig("SPL", ref_date="2026-09-30", stop=92.0), series, name="nosplit.db")
    assert g2["verdict"] == "LAGGED" and g2["exit_fill"] == pytest.approx(80.4)


def test_price_anomaly_is_retried_then_closes_as_void_and_leaves_the_means(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 20)
    series = {
        "ODD": [bar("2026-09-30", 50.0, 51.0, 49.0, 50.0), bar(RUN, 50.0)] + flat_then_close(d, 50.0, 51.0),
        "IWM": iwm_series(d[:9], 200.0, 200.0),
    }
    ledger = SignalLedger(tmp_path / "v.db")
    sid = ledger.record_signal(sig("ODD", ref_date="2026-09-30"), cfg=CFG)  # bucket 1: 5 days + 5 no-bar days
    ledger.grade_all(fetcher_for(series), AS_OF, cfg=CFG)
    g = grade_row(ledger, sid)
    assert g["grade_flag"] == "price_anomaly" and g["verdict"] == "PENDING" and g["exit_date"] is None
    series["IWM"] = iwm_series(d, 200.0, 200.0)
    ledger.grade_all(fetcher_for(series), AS_OF, cfg=CFG)
    g = grade_row(ledger, sid)
    assert g["verdict"] == "VOID" and g["exit_date"] == d[9] and g["excess_after_cost"] is None
    b1 = ledger.get_scorecard(AS_OF, cfg=CFG)["buckets"]["bucket_1"]
    assert b1["void"] == 1 and b1["n_closed"] == 0
    assert ledger.pending_report(AS_OF, CFG)["anomalies"] == []  # closed, so no longer pending


# ---- item 13: cost tiers and total return ------------------------------------------------------------------------

def test_cost_tiers_by_dollar_volume() -> None:
    assert cost_per_side_for(500e6, CFG) == 0.001
    assert cost_per_side_for(50e6, CFG) == 0.002
    assert cost_per_side_for(8e6, CFG) == 0.0035
    assert cost_per_side_for(1e6, CFG) == 0.006
    assert cost_per_side_for(None, CFG) == CFG.grading_cost_per_side == 0.006


def test_thin_stock_pays_its_tier_and_dollar_volume_is_read_from_bars_when_not_stored(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    hist = [dict(bar(x, 100.0), volume=30_000.0) for x in ("2026-09-28", "2026-09-29", "2026-09-30", RUN)]  # $3M a day
    series = {"THN": hist + flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 200.0)}
    s = sig("THN")
    s.pop("avg_dollar_volume")
    _, _, g = run_one(tmp_path, s, series)
    assert g["cost_per_side"] == 0.006
    assert g["excess_after_cost"] == pytest.approx(0.05 - 0.012, abs=1e-9)


def test_dividends_count_on_both_sides(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    stock = flat_then_close(d, 100.0, 100.0)
    iwm = iwm_series(d, 200.0, 200.0)
    # A 2% dividend goes ex on day 3: the adjusted close is 2% lower than the close on the days before it.
    for i, b in enumerate(stock):
        b["adj_close"] = b["close"] * (0.98 if i < 2 else 1.0)
    for i, b in enumerate(iwm):
        b["adj_close"] = b["close"] * (0.99 if i < 2 else 1.0)
    _, _, g = run_one(tmp_path, sig(), {"AAA": stock, "IWM": iwm})
    stock_tr, iwm_tr = 1 / 0.98 - 1, 1 / 0.99 - 1
    assert g["price_basis"] == "total_return"
    assert g["bench_ret"] == pytest.approx(iwm_tr, abs=1e-9)
    assert g["excess_after_cost"] == pytest.approx(stock_tr - 0.002 - iwm_tr, abs=1e-9)


# ---- item 6: shorts judged against the market --------------------------------------------------------------------

def test_short_down_3_while_iwm_up_4_lags_iwm_but_beat_the_market(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"SHT": flat_then_close(d, 100.0, 97.0), "IWM": iwm_series(d, 200.0, 208.0)}
    ledger, _, g = run_one(tmp_path, sig("SHT", "SHORT"), series)
    assert g["verdict"] == "LAGGED" and g["excess_after_cost"] == pytest.approx(0.03 - 0.002 - 0.04, abs=1e-9)
    assert g["market_rel_after_cost"] == pytest.approx(0.03 - 0.002 + 0.04, abs=1e-9)
    b1 = ledger.get_scorecard(AS_OF, cfg=CFG)["buckets"]["bucket_1"]
    assert b1["short"]["mean"] == pytest.approx(-0.012, abs=1e-9)  # opportunity cost line kept
    assert b1["short"]["mean_market_rel"] == pytest.approx(0.068, abs=1e-9)
    line = b1["critic_line"]
    assert "Shorts, judged on whether they fell more than IWM after costs: too few to judge yet" in line
    assert "Longs, judged against holding IWM after costs" in line and "not a warning sign" in line


def test_twenty_shorts_that_fell_more_than_iwm_read_fell_more(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "s.db")
    dates = weekdays_after("2026-09-01", 10)
    for i in range(20):
        sid = led.record_signal(sig(f"S{i}", "SHORT"), cfg=CFG)
        with led._connect() as conn:
            conn.execute(
                "INSERT INTO signal_grades (signal_id, graded_at, entry_date, exit_date, excess_after_cost, "
                "market_rel_after_cost, verdict) VALUES (?, 'x', ?, ?, -0.01, 0.03, 'LAGGED')",
                (sid, dates[i % 10], dates[i % 10]),
            )
    b1 = led.get_scorecard(AS_OF, cfg=CFG)["buckets"]["bucket_1"]
    assert b1["short"]["vs_market"]["reading"] == "fell more than IWM so far"
    assert "fell more than IWM so far" in b1["critic_line"]


# ---- item 11: entry zone ----------------------------------------------------------------------------------------

def test_gap_above_the_zone_is_recorded_and_split_out_on_the_scorecard(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"GAP": flat_then_close(d, 104.0, 108.0), "IN": flat_then_close(d, 100.0, 102.0),
              "IWM": iwm_series(d, 200.0, 200.0)}
    ledger = SignalLedger(tmp_path / "z.db")
    a = ledger.record_signal(sig("GAP"), cfg=CFG)
    b = ledger.record_signal(sig("IN"), cfg=CFG)
    ledger.grade_all(fetcher_for(series), AS_OF, cfg=CFG)
    assert grade_row(ledger, a)["entry_in_zone"] == 0 and grade_row(ledger, b)["entry_in_zone"] == 1
    fill = ledger.get_scorecard(AS_OF, cfg=CFG)["buckets"]["bucket_1"]["fill"]
    assert fill["all"]["n"] == 2 and fill["inside_zone"]["n"] == 1 and fill["outside_zone_n"] == 1


# ---- item 12: horizons stored per pick ---------------------------------------------------------------------------

def test_new_picks_store_40_and_120_day_horizons(tmp_path: Path) -> None:
    assert CFG.grading_horizon_days == {1: 5, 2: 40, 3: 120, 4: 40}
    led = SignalLedger(tmp_path / "h.db")
    led.record_signal(sig("B2", bucket=2), cfg=CFG)
    led.record_signal(sig("B3", bucket=3), cfg=CFG)
    led.record_signal(sig("B4", bucket=4), cfg=CFG)
    rows = {r["ticker"]: r["horizon_days"] for r in led.list_signals()}
    assert rows == {"B2": 40, "B3": 120, "B4": 40}


def test_bucket3_pick_closes_at_day_120(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 122)
    series = {"AAA": flat_then_close(d[:120], 100.0, 112.0) + [bar(x, 112.0) for x in d[120:]],
              "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g = run_one(tmp_path, sig(bucket=3), series)
    assert g["exit_date"] == d[119]


# ---- items 4 and 14: conviction and why the pick was made --------------------------------------------------------

def test_parse_conviction_forms() -> None:
    assert parse_conviction("- **Conviction**: 4/5 — two insiders bought $400k in the open market") == (
        4, "two insiders bought $400k in the open market")
    assert parse_conviction("- **Conviction**: 2 - thin volume") == (2, "thin volume")
    assert parse_conviction("- **Conviction**: 5") == (5, None)
    assert parse_conviction("- **Conviction**: 7/5 — off the scale") == (None, None)
    assert parse_conviction("- **Plain-English Takeaway**: conviction: 3 buyers") == (None, None)
    assert parse_conviction("no line at all") == (None, None)


def _payload(c: dict) -> dict:
    return {"run_date": "2026-12-03", "macro": {"choppy_regime": True},
            "buckets": {"bucket_1": [], "bucket_2": [c], "bucket_3": []}}


CAND = {
    "ticker": "APC", "bucket": 2, "horizon": "2-8w", "direction": "LONG", "score": 84.5, "market_cap": 9e8,
    "rvol_20d": 1.2, "reasons": ["Insider cluster: 3 buyers totaling $402,040 (non-10b5-1)",
                                 "Unusual bullish call flow (P/C vol 0.40)"],
    "warnings": [], "sec_urls": [], "metrics": {"as_of": "2026-12-02", "avg_dollar_vol_20d": 12_000_000.0},
    "ref_price": 20.0, "entry_low": 19.8, "entry_high": 20.2, "stop_price": 18.0, "target_price": 25.0,
    "reward_risk_ratio": 2.5, "sector": "Industrials", "industry": "Machinery",
}


def _card(conviction_line: str) -> str:
    return (
        "### [LONG] APC — Bucket 2 (2-8w)\n"
        "- **Ref Price**: $20.00 | **RVOL**: 1.20x | **Market Cap**: $900,000,000\n"
        "- **Entry Zone**: $19.80 - $20.20 | **Stop Price**: $18.00 | **Target Price**: $25.00 (R:R 2.50)\n"
        "- **Catalyst Check**: per the Form 4s filed 2026-12-01, the CEO and CFO bought in the open market.\n"
        f"{conviction_line}"
        "- **How this fails (Invalidation)**: a close under the stop.\n"
    )


def test_card_conviction_and_context_reach_the_signals_table(tmp_path: Path) -> None:
    res = validate_report_text(_card("- **Conviction**: 4/5 — insiders bought with their own money\n"), _payload(CAND),
                               cfg=CFG)
    assert res.ok, res.errors
    s = dict(res.parsed_signals[0], run_date="2026-12-03")
    led = SignalLedger(tmp_path / "c.db")
    led.record_signal(s, cfg=CFG)
    row = led.list_signals()[0]
    assert row["conviction"] == 4 and row["conviction_reason"] == "insiders bought with their own money"
    assert row["screen_score"] == 84.5 and row["trigger_type"] == "insider_cluster"
    assert row["triggers_json"] == '["insider_cluster", "options_flow"]'
    assert (row["sector"], row["industry"], row["regime"]) == ("Industrials", "Machinery", "choppy")
    assert row["avg_dollar_volume"] == 12_000_000.0 and row["horizon_days"] == 40
    assert row["catalyst_summary"].startswith("per the Form 4s filed 2026-12-01")


def test_missing_conviction_is_null_never_a_default_three(tmp_path: Path) -> None:
    res = validate_report_text(_card(""), _payload(CAND), cfg=CFG)
    assert res.ok, res.errors
    led = SignalLedger(tmp_path / "n.db")
    led.record_signal(dict(res.parsed_signals[0], run_date="2026-12-03"), cfg=CFG)
    led.record_signal(sig("ZZZ", conviction=9), cfg=CFG)
    assert {r["ticker"]: r["conviction"] for r in led.list_signals()} == {"APC": None, "ZZZ": None}


def test_shadow_rows_carry_the_same_context(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "sh.db")
    led.record_shadow_candidates(_payload(CAND), "2026-12-03")
    row = led.list_signals(shadow=True)[0]
    assert row["trigger_type"] == "insider_cluster" and row["screen_score"] == 84.5 and row["regime"] == "choppy"
    assert row["catalyst_summary"].startswith("Insider cluster") and row["conviction"] is None


def test_trigger_tags_for_each_screener() -> None:
    assert derive_triggers({"bucket": 1, "direction": "LONG", "reasons": ["RVOL20=5.26x", "Close > SMA50 > SMA200"]}) == [
        "volume_trend"]
    assert derive_triggers({"bucket": 1, "direction": "LONG", "reasons": ["RVOL20=3x", "x", "55d breakout close"]}) == [
        "breakout_55d"]
    assert derive_triggers({"bucket": 3, "direction": "SHORT", "reasons": [
        "Accrual divergence: (NI - OCF)/Assets = 31.8% (>8%)", "Cash runway 1.3 quarters (<4q) with active shelf (S-3)"]}) == [
        "cash_runway", "accruals"]
    assert derive_triggers({"bucket": 3, "direction": "LONG", "trigger_type": "fundamental_prescreen",
                            "reasons": ["Quality Growth Investing: TTM rev growth=43.8% (>=15%)"]}) == [
        "fundamental_prescreen", "quality_growth"]
    assert signal_context({"bucket": 2, "direction": "SHORT", "reasons": []}, {})["regime"] is None


def test_scorecard_breaks_down_by_conviction_and_trigger_and_the_page_shows_it(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "b.db")
    dates = weekdays_after("2026-09-01", 4)
    for i, (conv, trig) in enumerate([(4, "insider_cluster"), (4, "value"), (None, "value"), (2, "breakout_20d")]):
        sid = led.record_signal(sig(f"P{i}", conviction=conv, trigger_type=trig, triggers=[trig]), cfg=CFG)
        with led._connect() as conn:
            conn.execute(
                "INSERT INTO signal_grades (signal_id, graded_at, entry_date, exit_date, excess_after_cost, "
                "entry_in_zone, verdict) VALUES (?, 'x', ?, ?, 0.02, 1, 'BEAT')",
                (sid, dates[i], dates[i]),
            )
    card = led.get_scorecard(AS_OF, cfg=CFG)
    assert card["by_conviction"]["4"]["n"] == 2 and card["by_conviction"]["not given"]["n"] == 1
    assert card["by_trigger"]["value"]["n"] == 2 and card["by_trigger"]["insider_cluster"]["n"] == 1
    html = render_report_html("# Equity Pulse Daily Research Brief — 2026-12-03\n",
                              {"run_date": "2026-12-03", "buckets": {}}, ctx={"scorecard": card})
    for text in ("By the analyst&#x27;s conviction", "By what triggered the pick", "insiders buying together",
                 "Shorts vs the market", "Filled inside the entry zone", "not a warning sign"):
        assert text in html, text


# ---- Ted's 20-day alpha vs SPY ----------------------------------------------------------------------------------

def test_alpha_spy_20d_is_filled(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 25)
    series = {"AAA": flat_then_close(d[:20], 100.0, 100.0) + [bar(x, 100.0) for x in d[20:]],
              "IWM": [bar(RUN, 200.0)] + iwm_series(d, 200.0, 200.0),
              "SPY": [bar(RUN, 500.0)] + [bar(x, 500.0 if i != 19 else 510.0) for i, x in enumerate(d)]}
    _, _, g = run_one(tmp_path, sig(bucket=2, stop=50.0, target=200.0), series)
    assert g["alpha_spy_20d"] == pytest.approx(0.0 - 0.02, abs=1e-6)


# ---- migration of the existing ledger ----------------------------------------------------------------------------

_OLD_SIGNALS = """
CREATE TABLE {t} (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT NOT NULL, ticker TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('LONG', 'SHORT')), bucket INTEGER NOT NULL CHECK(bucket IN (1, 2, 3)),
    market_cap REAL, ref_price REAL NOT NULL, entry_low REAL NOT NULL, entry_high REAL NOT NULL,
    stop_price REAL NOT NULL, target_price REAL NOT NULL, reward_risk_ratio REAL NOT NULL,
    conviction INTEGER NOT NULL DEFAULT 3 CHECK(conviction BETWEEN 1 AND 5), catalyst_summary TEXT DEFAULT '',
    sec_urls_json TEXT DEFAULT '[]', critic_warnings TEXT DEFAULT '', ref_date TEXT, setup_hash TEXT, model_id TEXT);
CREATE TABLE {g} (signal_id INTEGER PRIMARY KEY REFERENCES {t}(id) ON DELETE CASCADE, ret_1d REAL, ret_5d REAL,
    ret_20d REAL, ret_60d REAL, alpha_spy_20d REAL, alpha_iwm_20d REAL, max_favorable_excursion REAL,
    max_adverse_excursion REAL, latest_price REAL, latest_date TEXT, latest_ret REAL,
    outcome_status TEXT NOT NULL DEFAULT 'OPEN', graded_at TEXT NOT NULL, entry_date TEXT, entry_fill REAL,
    exit_date TEXT, exit_fill REAL, excess_after_cost REAL, grade_flag TEXT, verdict TEXT NOT NULL DEFAULT 'PENDING');
CREATE UNIQUE INDEX uq_{t}_day ON {t}(run_date, ticker, direction, bucket);
"""


def _old_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    for t, g in (("signals", "signal_grades"), ("shadow_signals", "shadow_grades")):
        conn.executescript(_OLD_SIGNALS.format(t=t, g=g))
        for i, b in enumerate((1, 2, 3), start=1):
            conn.execute(
                f"INSERT INTO {t} (id, run_date, ticker, direction, bucket, ref_price, entry_low, entry_high, "
                "stop_price, target_price, reward_risk_ratio) VALUES (?, '2026-12-01', ?, 'LONG', ?, 10, 9.9, 10.1, 9, 13, 2.5)",
                (i * 3, f"T{b}", b),
            )
        conn.execute(f"INSERT INTO {g} (signal_id, graded_at, exit_date, excess_after_cost, verdict) "
                     "VALUES (3, 'x', '2026-12-08', 0.01, 'BEAT')")
    conn.commit()
    conn.close()


def test_migration_keeps_rows_ids_grades_and_old_horizons_and_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    _old_db(db)
    led = SignalLedger(db)
    rows = {r["ticker"]: r for r in led.list_signals()}
    assert {t: (r["id"], r["conviction"], r["horizon_days"]) for t, r in rows.items()} == {
        "T1": (3, None, 5), "T2": (6, None, 20), "T3": (9, None, 60)}
    assert grade_row(led, 3)["verdict"] == "BEAT" and grade_row(led, 3)["excess_after_cost"] == 0.01
    with led._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        idx = {r[1] for r in conn.execute("PRAGMA index_list(signals)").fetchall()}
        assert {"uq_signals_day", "idx_signals_ticker_bucket_date"} <= idx
    assert led.record_signal(sig("NEW"), cfg=CFG) == 10  # AUTOINCREMENT continues past the copied ids
    assert led.record_signal(dict(sig("T1"), run_date="2026-12-01", bucket=1)) == 0  # unique day index still holds
    # Second open: nothing changes
    before = [dict(r) for r in led.list_signals()] + [dict(r) for r in led.list_signals(shadow=True)]
    led2 = SignalLedger(db)
    assert [dict(r) for r in led2.list_signals()] + [dict(r) for r in led2.list_signals(shadow=True)] == before


def test_migration_on_a_copy_of_the_real_ledger_if_present(tmp_path: Path) -> None:
    real = Path(__file__).resolve().parents[1] / "data" / "signal_ledger.db"
    if not real.exists():
        pytest.skip("no real ledger on this machine")
    copy = tmp_path / "copy.db"
    src = sqlite3.connect(f"{real.resolve().as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(copy)
    src.backup(dst)  # read-only copy: the real file is never opened for writing
    src.close()
    dst.row_factory = sqlite3.Row
    sig_before = [dict(r) for r in dst.execute("SELECT * FROM signals ORDER BY id").fetchall()]
    grades_before = [dict(r) for r in dst.execute("SELECT * FROM signal_grades ORDER BY signal_id").fetchall()]
    dst.close()
    led = SignalLedger(copy)
    with led._connect() as conn:
        sig_after = [dict(r) for r in conn.execute("SELECT * FROM signals ORDER BY id").fetchall()]
        grades_after = [dict(r) for r in conn.execute("SELECT * FROM signal_grades ORDER BY signal_id").fetchall()]
        joined = conn.execute("SELECT COUNT(*) FROM signal_grades g JOIN signals s ON s.id = g.signal_id").fetchone()[0]
    # Every old value survives except the hard-coded conviction default, now NULL; grade rows are untouched.
    assert [{k: v for k, v in r.items() if k != "conviction"} for r in sig_before] == [
        {k: r[k] for k in sig_before[0] if k != "conviction"} for r in sig_after] if sig_before else True
    assert [{k: r[k] for k in (grades_before[0] if grades_before else {})} for r in grades_after] == grades_before
    assert joined == len(grades_before)
    # Only rows written before the migration (through 2026-12-03); later picks carry a real conviction and the
    # newer horizons (40, 120) from the 2026-12-04 setup.
    old_rows = [r for r in sig_after if r["run_date"] <= "2026-12-03"]
    assert all(r["conviction"] is None and r["horizon_days"] in (5, 20, 60) for r in old_rows)
    SignalLedger(copy)  # idempotent
