"""Hermetic tests for the signal ledger: honest grading vs IWM after costs, no-bar cases, scorecard, judging rule."""

import dataclasses
import datetime as dt
import itertools
from pathlib import Path

import pytest

from src.config import load_universe_config
from src.ledger.store import SignalLedger, signed_return

CFG = load_universe_config()
RUN = "2026-10-01"  # Thursday; the first trading day after it is 2026-10-02


def weekdays_after(start: str, n: int) -> list[str]:
    d = dt.date.fromisoformat(start)
    out: list[str] = []
    while len(out) < n:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.isoformat())
    return out


def bar(date: str, o: float, h: float | None = None, lo: float | None = None, c: float | None = None) -> dict:
    c = o if c is None else c
    return {"date": date, "open": o, "high": h if h is not None else max(o, c), "low": lo if lo is not None else min(o, c), "close": c}


def flat_then_close(dates: list[str], entry_open: float, last_close: float, pad: float = 0.5) -> list[dict]:
    """Bars hovering near the entry open (never near a 90/130 stop-target), last close fixed."""
    bars = []
    for i, d in enumerate(dates):
        c = last_close if i == len(dates) - 1 else entry_open
        o = entry_open if i == 0 else c
        bars.append(bar(d, o, max(o, c) + pad, min(o, c) - pad, c))
    return bars


def iwm_series(dates: list[str], open0: float, last_close: float) -> list[dict]:
    out = []
    for i, d in enumerate(dates):
        c = last_close if i == len(dates) - 1 else open0
        out.append(bar(d, open0 if i == 0 else c, c, c, c))
    return out


def fetcher_for(series: dict[str, list[dict]]):
    def _f(ticker: str, start: str) -> list[dict]:
        return [b for b in series.get(ticker, []) if b["date"] >= start]

    return _f


def sig(ticker: str = "AAA", direction: str = "LONG", bucket: int = 1, ref: float = 100.0, stop: float = 90.0, target: float = 130.0, **extra) -> dict:
    s = {
        "run_date": RUN, "ticker": ticker, "direction": direction, "bucket": bucket, "market_cap": 500_000_000,
        "ref_price": ref, "entry_low": ref * 0.99, "entry_high": ref * 1.01, "stop_price": stop,
        "target_price": target, "reward_risk_ratio": 2.5,
        "avg_dollar_volume": 500_000_000.0,  # top cost tier (0.10% per side), so the cost arithmetic below holds
    }
    if direction == "SHORT":
        s["stop_price"], s["target_price"] = (110.0, 70.0) if stop == 90.0 and target == 130.0 else (stop, target)
    s.update(extra)
    return s


def grade_row(ledger: SignalLedger, signal_id: int) -> dict:
    with ledger._connect() as conn:
        return dict(conn.execute("SELECT * FROM signal_grades WHERE signal_id = ?", (signal_id,)).fetchone())


def run_one(tmp_path: Path, signal: dict, series: dict, cfg=CFG, name: str = "l.db") -> tuple[SignalLedger, int, dict]:
    ledger = SignalLedger(tmp_path / name)
    sid = ledger.record_signal(signal, cfg=cfg)  # the horizon in force at recording is stored with the pick
    ledger.grade_ledger(fetcher_for(series), as_of=dt.date(2026, 12, 31), cfg=cfg)
    return ledger, sid, grade_row(ledger, sid)


def test_signed_return_long_and_short() -> None:
    assert round(signed_return("LONG", 100.0, 110.0), 4) == 0.10
    assert round(signed_return("SHORT", 100.0, 90.0), 4) == 0.10
    assert round(signed_return("SHORT", 100.0, 110.0), 4) == -0.10


def test_long_up_3_vs_iwm_up_4_is_lagged(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"AAA": flat_then_close(d, 100.0, 103.0), "IWM": iwm_series(d, 200.0, 208.0)}
    _, _, g = run_one(tmp_path, sig(), series)
    assert g["verdict"] == "LAGGED"  # raw return 3% > 0 would have been a "win" under the old rule
    assert g["excess_after_cost"] == pytest.approx(-0.012, abs=1e-9)
    assert g["entry_date"] == d[0] and g["exit_date"] == d[4]


def test_long_up_5_vs_iwm_up_1_beats_with_excess_0038(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"AAA": flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 202.0)}
    _, _, g = run_one(tmp_path, sig(), series)
    assert g["verdict"] == "BEAT"
    assert g["excess_after_cost"] == pytest.approx(0.038, abs=1e-9)


def test_short_down_3_vs_iwm_up_4_is_lagged(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"SHRT": flat_then_close(d, 100.0, 97.0), "IWM": iwm_series(d, 200.0, 208.0)}
    _, _, g = run_one(tmp_path, sig("SHRT", "SHORT"), series)
    assert g["verdict"] == "LAGGED"
    assert g["excess_after_cost"] == pytest.approx(-0.012, abs=1e-9)


def test_long_gap_through_stop_fills_at_the_open(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    bars = [bar(d[0], 100.0, 101.0, 99.0, 100.0), bar(d[1], 80.0, 81.0, 78.0, 79.0)]
    series = {"AAA": bars, "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g = run_one(tmp_path, sig(stop=95.0), series)
    assert g["exit_fill"] == 80.0 and g["exit_date"] == d[1]
    assert g["verdict"] == "LAGGED"


def test_short_gap_up_through_stop_and_target_gap(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"SHRT": [bar(d[0], 100.0, 101.0, 99.0, 100.0), bar(d[1], 120.0, 121.0, 119.0, 120.0)], "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g = run_one(tmp_path, sig("SHRT", "SHORT"), series)
    assert g["exit_fill"] == 120.0  # SHORT stop 110, opened at 120
    series2 = {"AAA": [bar(d[0], 100.0, 101.0, 99.0, 100.0), bar(d[1], 140.0, 141.0, 139.0, 140.0)], "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g2 = run_one(tmp_path, sig(), series2, name="l2.db")
    assert g2["exit_fill"] == 140.0  # LONG target 130, gap up fills at the open


def test_same_bar_touching_both_counts_as_stop(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"AAA": [bar(d[0], 100.0, 135.0, 85.0, 100.0)], "IWM": iwm_series(d, 200.0, 200.0)}
    _, _, g = run_one(tmp_path, sig(), series)
    assert g["exit_fill"] == 90.0


def test_excess_exactly_zero_is_lagged(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    # raw +2.2%, cost 0.2%, benchmark +2.0% -> excess 0
    series = {"AAA": flat_then_close(d, 100.0, 102.2), "IWM": iwm_series(d, 200.0, 204.0)}
    _, _, g = run_one(tmp_path, sig(), series)
    assert g["excess_after_cost"] == 0
    assert g["verdict"] == "LAGGED"


def test_grading_twice_leaves_a_closed_row_unchanged(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    series = {"AAA": flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 202.0)}
    ledger, sid, first = run_one(tmp_path, sig(), series)
    changed = {"AAA": flat_then_close(d, 100.0, 50.0), "IWM": iwm_series(d, 200.0, 100.0)}
    n = ledger.grade_ledger(fetcher_for(changed), as_of=dt.date(2026, 12, 31), cfg=CFG)
    assert n == 0
    assert grade_row(ledger, sid) == first


def test_bucket3_closed_at_day_60_appears_in_scorecard(tmp_path: Path) -> None:
    # A bucket 3 pick recorded under the old 60-day horizon keeps it.
    d = weekdays_after(RUN, 62)
    series = {"AAA": flat_then_close(d[:60], 100.0, 112.0) + [bar(x, 112.0) for x in d[60:]], "IWM": iwm_series(d, 200.0, 200.0)}
    ledger, sid, g = run_one(tmp_path, sig(bucket=3, horizon_days=60), series)
    assert g["exit_date"] == d[59] and g["verdict"] == "BEAT"
    sc = ledger.get_scorecard(dt.date(2026, 12, 31), cfg=CFG)
    assert sc["buckets"]["bucket_3"]["n_closed"] == 1
    assert sc["buckets"]["bucket_3"]["too_few"] is True


def test_no_entry_is_counted_and_left_out_of_the_mean(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    ledger, sid, g = run_one(tmp_path, sig("GONE"), {"IWM": iwm_series(d, 200.0, 200.0)})
    assert g["verdict"] == "NO_ENTRY" and g["exit_date"] == d[4] and g["excess_after_cost"] is None
    b1 = ledger.get_scorecard(dt.date(2026, 12, 31), cfg=CFG)["buckets"]["bucket_1"]
    assert b1["no_entry"] == 1 and b1["n_closed"] == 0 and b1["mean_excess"] is None


def test_zero_bars_with_only_3_benchmark_bars_stays_pending(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 3)
    _, _, g = run_one(tmp_path, sig("GONE"), {"IWM": iwm_series(d, 200.0, 200.0)})
    assert g["verdict"] == "PENDING" and g["exit_date"] is None


def test_bars_that_stop_close_at_last_close_with_data_gap(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 7)
    series = {"HALT": [bar(d[0], 100.0, 101.0, 99.0, 100.0), bar(d[1], 100.0, 101.0, 99.0, 98.0)], "IWM": iwm_series(d, 200.0, 200.0)}
    ledger, sid, g = run_one(tmp_path, sig("HALT", bucket=2), series)
    assert g["verdict"] in ("BEAT", "LAGGED") and g["grade_flag"] == "data_gap"
    assert g["exit_fill"] == 98.0 and g["exit_date"] == d[1]
    b2 = ledger.get_scorecard(dt.date(2026, 12, 31), cfg=CFG)["buckets"]["bucket_2"]
    assert b2["n_closed"] == 1 and b2["data_gap"] == 1


def test_ref_date_restated_in_half_is_price_anomaly_and_pending(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 6)
    series = {
        "SPLT": [bar("2026-09-30", 50.0, 51.0, 49.0, 50.0), bar(RUN, 50.0)] + flat_then_close(d, 50.0, 51.0),
        "IWM": iwm_series(d, 200.0, 200.0),
    }
    _, _, g = run_one(tmp_path, sig("SPLT", ref_date="2026-09-30"), series)
    assert g["grade_flag"] == "price_anomaly" and g["verdict"] == "PENDING" and g["exit_fill"] is None


def test_open_30pct_below_unchanged_ref_close_is_graded_normally(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 6)
    series = {
        "DROP": [bar("2026-09-30", 100.0, 101.0, 99.0, 100.0), bar(RUN, 100.0), bar(d[0], 70.0, 71.0, 69.0, 70.0)],
        "IWM": iwm_series(d, 200.0, 200.0),
    }
    _, _, g = run_one(tmp_path, sig("DROP", ref_date="2026-09-30", stop=95.0), series)
    assert g["grade_flag"] is None and g["verdict"] == "LAGGED" and g["exit_fill"] == 70.0


def test_stock_up_25pct_on_run_date_itself_is_graded_normally(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 6)
    series = {
        "POP": [bar("2026-09-30", 100.0, 101.0, 99.0, 100.0), bar(RUN, 100.0, 126.0, 99.0, 125.0)] + flat_then_close(d, 125.0, 125.0),
        "IWM": iwm_series(d, 200.0, 200.0),
    }
    _, _, g = run_one(tmp_path, sig("POP", ref_date="2026-09-30"), series)
    assert g["grade_flag"] is None


_COUNTER = itertools.count()


def _excess_and_exit(tmp_path: Path, cfg, series: dict, bucket: int = 1) -> tuple[float | None, str | None, str]:
    _, _, g = run_one(tmp_path, sig(bucket=bucket), series, cfg=cfg, name=f"w{next(_COUNTER)}.db")
    return g["excess_after_cost"], g["exit_date"], g["verdict"]


def test_each_grading_key_is_wired(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 30)
    base = {"AAA": flat_then_close(d[:5], 100.0, 105.0) + [bar(x, 105.0 + i, 106.0 + i, 104.0 + i, 105.0 + i) for i, x in enumerate(d[5:20], 1)],
            "IWM": iwm_series(d, 200.0, 200.0)}
    x0, e0, _ = _excess_and_exit(tmp_path, CFG, base)
    # cost_tiers: the pick's $500M dollar volume falls in the top tier, so raising that tier's cost moves the excess
    tiers = ((100_000_000.0, 0.01),) + CFG.grading_cost_tiers[1:]
    x1, _, _ = _excess_and_exit(tmp_path, dataclasses.replace(CFG, grading_cost_tiers=tiers), base)
    assert x1 == pytest.approx(x0 - 0.018, abs=1e-9)
    # horizon_days: bucket 1 at 10 days exits later
    _, e2, _ = _excess_and_exit(tmp_path, dataclasses.replace(CFG, grading_horizon_days={1: 10, 2: 20, 3: 60}), base)
    assert e0 == d[4] and e2 == d[9]
    # benchmark: a different symbol with a different move changes the excess
    alt = dict(base)
    alt["QQQ"] = iwm_series(d[:5], 100.0, 110.0) + [bar(x, 110.0) for x in d[5:]]
    x3, _, _ = _excess_and_exit(tmp_path, dataclasses.replace(CFG, grading_benchmark="QQQ"), alt)
    assert x3 == pytest.approx(x0 - 0.10, abs=1e-9)
    # no_bar_days: 3 benchmark bars close a never-priced pick only when the key is 3
    gone = {"IWM": iwm_series(d[:3], 200.0, 200.0)}
    _, _, v_default = _excess_and_exit(tmp_path, CFG, gone)
    _, e4, v3 = _excess_and_exit(tmp_path, dataclasses.replace(CFG, grading_no_bar_days=3), gone)
    assert v_default == "PENDING" and v3 == "NO_ENTRY" and e4 == d[2]
    # restate_max: a 30% restated ref_date bar is an anomaly at 0.20 but not at 0.50
    rest = {"AAA": [bar("2026-09-30", 70.0, 70.0, 70.0, 70.0)] + base["AAA"], "IWM": base["IWM"]}
    _, _, g_a = run_one(tmp_path, sig(ref_date="2026-09-30"), rest, cfg=CFG, name="r1.db")
    _, _, g_b = run_one(tmp_path, sig(ref_date="2026-09-30"), rest, cfg=dataclasses.replace(CFG, grading_restate_max=0.5), name="r2.db")
    assert g_a["grade_flag"] == "price_anomaly" and g_b["grade_flag"] is None


def test_record_signal_ignores_a_duplicate_day(tmp_path: Path) -> None:
    ledger = SignalLedger(tmp_path / "d.db")
    assert ledger.record_signal(sig()) > 0
    assert ledger.record_signal(sig()) == 0
    assert len(ledger.list_signals()) == 1


def test_previous_day_panel_uses_benchmark_verdicts(tmp_path: Path) -> None:
    d = weekdays_after(RUN, 5)
    ledger = SignalLedger(tmp_path / "p.db")
    ledger.record_signal(sig("WIN"))
    ledger.record_signal(sig("LAG"))
    series = {
        "WIN": flat_then_close(d, 100.0, 105.0),
        "LAG": flat_then_close(d, 100.0, 101.0),
        "IWM": iwm_series(d, 200.0, 202.0),
    }
    ledger.grade_ledger(fetcher_for(series), as_of=dt.date(2026, 10, 9), cfg=CFG)
    acc = ledger.get_previous_day_accuracy(as_of=dt.date(2026, 10, 9))
    by = {x["ticker"]: x for x in acc["items"]}
    assert by["WIN"]["verdict"] == "BEAT" and by["LAG"]["verdict"] == "LAGGED"
    assert acc["evaluated_count"] == 2 and acc["beat_rate_pct"] == 50.0


def test_previous_day_panel_lists_older_picks_that_closed_since_the_last_run(tmp_path: Path) -> None:
    """The last run's picks are unpriced the next morning; the older picks that closed since that run carry the
    gradable news, so they are listed (once) with their verdict, and nothing earlier is."""
    d = weekdays_after(RUN, 5)
    ledger = SignalLedger(tmp_path / "c.db")
    win_id = ledger.record_signal(sig("WIN"), cfg=CFG)
    ledger.record_signal(sig("LAG"), cfg=CFG)
    series = {"WIN": flat_then_close(d, 100.0, 105.0), "LAG": flat_then_close(d, 100.0, 101.0),
              "IWM": iwm_series(d, 200.0, 202.0)}
    ledger.grade_ledger(fetcher_for(series), as_of=dt.date(2026, 10, 9), cfg=CFG)
    exit_date = grade_row(ledger, win_id)["exit_date"]
    assert exit_date is not None

    ledger.record_signal(sig("NEW", run_date=exit_date), cfg=CFG)  # the last run, on the day both closed
    as_of = dt.date.fromisoformat(exit_date) + dt.timedelta(days=1)
    acc = ledger.get_previous_day_accuracy(as_of=as_of)
    assert [x["ticker"] for x in acc["items"]] == ["NEW"]
    closed = {c["ticker"]: c for c in acc["closed_since_last_brief"]}
    assert set(closed) == {"WIN", "LAG"} and closed["WIN"]["verdict"] == "BEAT" and closed["LAG"]["verdict"] == "LAGGED"
    assert closed["WIN"]["picked_on"] == RUN and closed["WIN"]["closed_on"] == exit_date
    s = acc["plain_english_summary"]
    assert "1 pick from" in s and "still open" in s and "Closed since then: WIN (long, picked 2026-10-01)" in s
    assert "beat IWM (by" in s and "lagged IWM (by" in s

    # The brief marks them reported: a same-day re-run still lists them, a later brief does not (audit finding 1:
    # a day with no new picks must not repeat them).
    ledger.mark_closes_reported([c["signal_id"] for c in acc["closed_since_last_brief"]], as_of.isoformat())
    assert len(ledger.get_previous_day_accuracy(as_of=as_of)["closed_since_last_brief"]) == 2
    acc2 = ledger.get_previous_day_accuracy(as_of=as_of + dt.timedelta(days=1))  # no new pick in between
    assert acc2["closed_since_last_brief"] == [] and "Closed since" not in acc2["plain_english_summary"]


def test_a_close_found_late_is_still_reported(tmp_path: Path) -> None:
    """Audit finding 2: a data-gap close is dated back to the last bar, before the last run; unreported, it is listed."""
    d = weekdays_after(RUN, 5)
    ledger = SignalLedger(tmp_path / "late.db")
    sid = ledger.record_signal(sig("OLD"), cfg=CFG)
    ledger.grade_ledger(fetcher_for({"OLD": flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 202.0)}),
                        as_of=dt.date(2026, 10, 9), cfg=CFG)
    exit_date = grade_row(ledger, sid)["exit_date"]
    later_run = (dt.date.fromisoformat(exit_date) + dt.timedelta(days=4)).isoformat()  # a run after the exit date
    ledger.record_signal(sig("NEW", run_date=later_run), cfg=CFG)
    acc = ledger.get_previous_day_accuracy(as_of=dt.date.fromisoformat(later_run) + dt.timedelta(days=1))
    assert [c["ticker"] for c in acc["closed_since_last_brief"]] == ["OLD"]


def test_closed_list_reads_without_writing_and_honours_every_receipt(tmp_path: Path) -> None:
    """Re-audit findings 3-5: the reader works on a read-only ledger made before the receipts table; an old close
    is listed however late it was found; a close already reported as a last-run pick is not news later."""
    import sqlite3

    d = weekdays_after(RUN, 5)
    path = tmp_path / "r.db"
    ledger = SignalLedger(path)
    sid = ledger.record_signal(sig("OLD"), cfg=CFG)
    ledger.grade_ledger(fetcher_for({"OLD": flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 202.0)}),
                        as_of=dt.date(2026, 10, 9), cfg=CFG)
    exit_date = dt.date.fromisoformat(grade_row(ledger, sid)["exit_date"])
    late_run = (exit_date + dt.timedelta(days=60)).isoformat()  # found long after it closed
    ledger.record_signal(sig("NEW", run_date=late_run), cfg=CFG)
    as_of = dt.date.fromisoformat(late_run) + dt.timedelta(days=1)

    with sqlite3.connect(path) as conn:  # a ledger from before the receipts table existed
        conn.execute("DROP TABLE closed_reports")
    ro = SignalLedger(path, read_only=True)
    assert [c["ticker"] for c in ro.get_previous_day_accuracy(as_of=as_of)["closed_since_last_brief"]] == ["OLD"]

    ledger = SignalLedger(path)  # a writable open restores the table
    ledger.mark_closes_reported([sid], exit_date.isoformat())  # e.g. reported earlier as a last-run pick
    assert ledger.get_previous_day_accuracy(as_of=as_of)["closed_since_last_brief"] == []


def test_closed_phrase_reads_the_verdict_and_names_ungraded_closes() -> None:
    """Audit findings 3 and 4: the word comes from the verdict, not the rounded figure; a pick that never traded,
    was voided or hit a data gap says so. Never-traded and voided picks are not gradable; a data-gap close is graded
    at its last price (the ledger's own rule), so only its wording is checked here."""
    from src.ledger.store import _closed_phrase, _how_closed

    base = {"ticker": "T", "direction": "LONG", "picked_on": "2026-10-01", "how_closed": "ran out of time"}
    assert "beat IWM (by 0.00%" in _closed_phrase({**base, "gradable": True, "verdict": "BEAT", "excess_pct": 0.0})
    short = {**base, "direction": "SHORT", "gradable": True, "verdict": "LAGGED",
             "verdict_vs_market": "FELL_MORE", "vs_market_pct": 0.0}
    assert "fell more than the market" in _closed_phrase(short)

    def row(verdict, flag=None, status="OPEN"):
        return {"verdict": verdict, "grade_flag": flag, "outcome_status": status}

    assert "never traded" in _how_closed(row("NO_ENTRY"))
    assert "voided" in _how_closed(row("VOID"))
    assert "stopped trading" in _how_closed(row("LAGGED", "data_gap", "TIME_EXPIRED"))
    assert _how_closed(row("BEAT", None, "HIT_TARGET")) == "hit its target"
    ungraded = {**base, "how_closed": _how_closed(row("NO_ENTRY")), "gradable": False, "verdict": "NO_ENTRY"}
    assert _closed_phrase(ungraded) == "T (long, picked 2026-10-01) never traded after the pick, so it was not graded"


def test_teds_stats_show_alongside_the_benchmark_verdict(tmp_path: Path) -> None:
    from src.render_html import render_report_html

    d = weekdays_after(RUN, 25)
    ledger = SignalLedger(tmp_path / "t.db")
    ledger.record_signal(sig("UP"))
    ledger.record_signal(sig("DN"))
    # UP: +2% next day, then hits its 130 target on day 3 (bucket 1). DN: -1% next day, flat, horizon exit at -1%.
    up = [bar(d[0], 100.0, 102.0, 99.5, 102.0), bar(d[1], 102.0, 103.0, 101.0, 102.0), bar(d[2], 102.0, 131.0, 101.0, 125.0)]
    up += [bar(x, 125.0, 126.0, 124.0, 125.0) for x in d[3:]]
    series = {
        "UP": up,
        "DN": [bar(x, 100.0, 100.5, 98.5, 99.0) for x in d],
        "IWM": [bar(RUN, 200.0)] + [bar(x, 200.0, 202.0, 199.0, 202.0) for x in d],
    }
    as_of = dt.date(2026, 10, 30)  # inside Ted's 30-day window; the fake feed already holds 25 sessions
    ledger.grade_ledger(fetcher_for(series), as_of=as_of, cfg=CFG)
    acc = ledger.get_previous_day_accuracy(as_of=as_of)
    # Ours is kept...
    assert acc["evaluated_count"] == 2 and acc["beat_rate_pct"] == 50.0 and acc["mean_excess_pct"] is not None
    # ...and Ted's next-day stats sit beside it: +2% and -1% -> 1 of 2 right, profit factor 2.0.
    assert acc["hit_rate_pct"] == 50.0 and acc["profit_factor"] == 2.0 and acc["avg_signed_return_pct"] == 0.5
    assert "hit rate" in acc["plain_english_summary"] and "beat IWM" in acc["plain_english_summary"]

    card = ledger.get_scorecard(as_of, cfg=CFG)
    ted = card["ted_30d"]["buckets"]["bucket_1"]
    assert ted["closed_signals"] == 2 and ted["win_pct"] == 50.0 and ted["avg_r_multiple"] == 2.5
    # 20-day alpha vs IWM is filled even though both picks closed before day 20 (backfill of Ted's columns only).
    assert ted["mean_alpha_iwm_20d_pct"] is not None
    assert card["buckets"]["bucket_1"]["n_closed"] == 2  # the benchmark scorecard is unchanged

    html_out = render_report_html("# Equity Pulse Daily Research Brief — 2026-10-30\n",
                                  {"run_date": "2026-10-30", "previous_day_accuracy": acc, "buckets": {}},
                                  ctx={"scorecard": card})
    for label in ("Prior-Day Beat Rate vs IWM", "Prior-Day Mean Excess", "Prior-Day Hit Rate", "Prior-Day Profit Factor",
                  "Win 50.0%", "Avg R +2.50", "mean 20-day alpha vs IWM"):
        assert label in html_out, label


# ---- step 6: judging rule, current setup, screen-alone baseline -------------------------------------------------

def insert_closed(ledger: SignalLedger, n: int, entry_days: int, excess, bucket: int = 1, shadow: bool = False,
                  setup_hash: str | None = None, model_id: str | None = None, prefix: str = "T") -> None:
    """Insert n closed picks spread over `entry_days` distinct entry dates, with the given excess values."""
    dates = weekdays_after("2026-09-01", entry_days)
    for i in range(n):
        s = sig(f"{prefix}{i}", bucket=bucket, setup_hash=setup_hash, model_id=model_id)
        sid = ledger.record_signal(s, shadow=shadow)
        x = excess(i) if callable(excess) else excess
        grade_t = "shadow_grades" if shadow else "signal_grades"
        with ledger._connect() as conn:
            conn.execute(
                f"INSERT INTO {grade_t} (signal_id, graded_at, entry_date, exit_date, excess_after_cost, verdict) "
                "VALUES (?, 'x', ?, ?, ?, ?)",
                (sid, dates[i % entry_days], dates[i % entry_days], x, "BEAT" if x > 0 else "LAGGED"),
            )


def bucket1(ledger: SignalLedger, **kw) -> dict:
    return ledger.get_scorecard(dt.date(2026, 12, 31), cfg=CFG, **kw)["buckets"]["bucket_1"]


def test_twenty_closed_on_ten_days_all_plus_two_is_ahead(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 20, 10, 0.02, setup_hash="H1", model_id="M")
    cs = bucket1(led, setup_hash="H1", model_id="M")["current_setup"]
    assert cs["reading"] == "ahead of IWM so far"
    assert "A reading, not proof" in cs["range_line"]


def test_nineteen_closed_is_too_few(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 19, 10, 0.02, setup_hash="H1", model_id="M")
    cs = bucket1(led, setup_hash="H1", model_id="M")["current_setup"]
    assert cs["reading"].startswith("too few to judge yet (19 of 20 picks")
    assert "no information either way, not a warning sign" in cs["reading"] and cs["no_information"] is True
    assert cs["range_line"] == "range: not yet"


def test_twenty_closed_on_four_days_is_too_few(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 20, 4, 0.02, setup_hash="H1", model_id="M")
    cs = bucket1(led, setup_hash="H1", model_id="M")["current_setup"]
    assert cs["reading"].startswith("too few to judge yet (20 of 20 picks, 4 of 10 days")


def test_alternating_plus_minus_five_is_no_clear_difference(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 20, 10, lambda i: 0.05 if i % 2 == 0 else -0.05, setup_hash="H1", model_id="M")
    cs = bucket1(led, setup_hash="H1", model_id="M")["current_setup"]
    assert cs["reading"] == "no clear difference from IWM"


def test_all_negative_is_behind(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 20, 10, -0.03, setup_hash="H1", model_id="M")
    assert bucket1(led, setup_hash="H1", model_id="M")["current_setup"]["reading"] == "behind IWM so far"


@pytest.mark.parametrize("n", [0, 1])
def test_scorecard_with_zero_or_one_closed_renders_range_not_yet(tmp_path: Path, n: int) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, n, 1, 0.02, setup_hash="H1", model_id="M")
    b = bucket1(led, setup_hash="H1", model_id="M")
    assert b["current_setup"]["range_line"] == "range: not yet"
    assert b["screen_alone"]["range_line"] == "range: not yet"
    assert b["n_closed"] == n


def test_current_setup_is_per_hash_and_model_while_all_time_keeps_count(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 3, 3, 0.02, setup_hash="H1", model_id="M")
    other = bucket1(led, setup_hash="H2", model_id="M")
    assert other["current_setup"]["n"] == 0 and other["current_setup"]["since_text"] == "new setup, no picks yet"
    assert other["n_closed"] == 3
    same_hash_new_model = bucket1(led, setup_hash="H1", model_id="M2")
    assert same_hash_new_model["current_setup"]["n"] == 0
    assert bucket1(led, setup_hash="H1", model_id="M")["current_setup"]["n"] == 3


def test_short_line_carries_the_paper_only_caveat_and_sides_are_separate(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "j.db")
    insert_closed(led, 2, 2, 0.01, prefix="L")
    sid = led.record_signal(sig("SS", "SHORT"))
    with led._connect() as conn:
        conn.execute("INSERT INTO signal_grades (signal_id, graded_at, entry_date, exit_date, excess_after_cost, verdict) VALUES (?, 'x', '2026-09-02', '2026-09-03', -0.04, 'LAGGED')", (sid,))
    b = bucket1(led)
    assert b["long"]["n"] == 2 and b["short"]["n"] == 1
    assert b["short"]["mean"] == pytest.approx(-0.04)
    assert "paper only: borrowing cost and availability are not modelled" in b["short_note"]


CAND_FIXTURE = {
    "run_date": "2026-12-02",
    "buckets": {
        "bucket_1": [
            {"ticker": "AAA", "direction": "LONG", "bucket": 1, "ref_price": 100.0, "entry_low": 99.0, "entry_high": 101.0, "stop_price": 90.0, "target_price": 130.0, "reward_risk_ratio": 3.0, "market_cap": 1e9, "metrics": {"as_of": "2026-12-01"}},
            {"ticker": "BBB", "direction": "SHORT", "bucket": 1, "ref_price": 50.0, "entry_low": 49.0, "entry_high": 51.0, "stop_price": 55.0, "target_price": 35.0, "reward_risk_ratio": 3.0, "market_cap": 1e9, "metrics": {"as_of": "2026-12-01"}},
        ],
        "bucket_2": [],
        "bucket_3": [
            {"ticker": "CCC", "direction": "LONG", "bucket": 3, "ref_price": 20.0, "entry_low": 19.0, "entry_high": 21.0, "stop_price": 17.0, "target_price": 28.0, "reward_risk_ratio": 2.7, "market_cap": 1e9, "metrics": {"as_of": "2026-12-01"}},
        ],
    },
}


def test_shadow_writes_every_candidate_and_no_signals_and_skips_open_repeats(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "s.db")
    assert led.record_shadow_candidates(CAND_FIXTURE, "2026-12-02") == 3
    assert len(led.list_signals(shadow=True)) == 3 and len(led.list_signals()) == 0
    assert led.record_shadow_candidates(CAND_FIXTURE, "2026-12-03") == 0  # same open candidates, next day
    assert len(led.list_signals(shadow=True)) == 3


def test_is_on_cooldown_ignores_shadow_rows(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "s.db")
    led.record_shadow_candidates(CAND_FIXTURE, "2026-12-02")
    assert led.is_on_cooldown("AAA", 1, dt.date(2026, 12, 3), 3) is False


def test_screen_alone_line_comes_from_shadow_rows_only(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "s.db")
    insert_closed(led, 20, 10, 0.02, shadow=True, prefix="SH")
    b = bucket1(led)
    assert b["screen_alone"]["reading"] == "ahead of IWM so far" and b["screen_alone"]["has_rows"]
    assert b["n_closed"] == 0


def test_shadow_and_real_tables_share_one_bar_fetch_per_ticker(tmp_path: Path) -> None:
    led = SignalLedger(tmp_path / "s.db")
    led.record_signal(sig("AAA"))
    one = dict(CAND_FIXTURE["buckets"]["bucket_1"][0], ticker="AAA")
    led.record_shadow_candidates({"buckets": {"bucket_1": [one], "bucket_2": [], "bucket_3": []}}, RUN)
    d = weekdays_after(RUN, 5)
    calls: list[str] = []
    series = {"AAA": flat_then_close(d, 100.0, 105.0), "IWM": iwm_series(d, 200.0, 202.0)}
    base = fetcher_for(series)

    def counting(t: str, s: str) -> list[dict]:
        calls.append(t)
        return base(t, s)

    led.grade_all(counting, dt.date(2026, 12, 31), cfg=CFG)
    assert sorted(calls) == ["AAA", "IWM", "SPY"]  # SPY once, for Ted's 20-day alpha vs SPY
