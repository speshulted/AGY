"""Sol audit 2026-12-03 finding 7: a VOID or price_anomaly pick leaves every scorecard mean, including Ted's 30-day
figures the critic gets and the prior-day direction stats. Hermetic: fake bars, temp database."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from src.ledger.store import SignalLedger
from tests.test_ledger import CFG, RUN, bar, fetcher_for, flat_then_close, grade_row, iwm_series, sig, weekdays_after

SOON = dt.date.fromisoformat(RUN) + dt.timedelta(days=20)


def _void_ledger(tmp_path: Path, closed: bool) -> tuple[SignalLedger, int]:
    # The stock recorded at $100 reads $50 on its ref date today with no split: history re-stated.
    d = weekdays_after(RUN, 30)
    series = {
        "ODD": [bar("2026-09-30", 50.0, 51.0, 49.0, 50.0), bar(RUN, 50.0)] + flat_then_close(d, 50.0, 75.0),
        "IWM": iwm_series(d if closed else d[:3], 200.0, 200.0),
    }
    ledger = SignalLedger(tmp_path / "v.db")
    sid = ledger.record_signal(sig("ODD", ref=100.0, ref_date="2026-09-30"), cfg=CFG)
    ledger.grade_all(fetcher_for(series), SOON, cfg=CFG)
    return ledger, sid


def test_void_pick_leaves_teds_30_day_means(tmp_path: Path) -> None:
    ledger, sid = _void_ledger(tmp_path, closed=True)
    assert grade_row(ledger, sid)["verdict"] == "VOID"
    b1 = ledger.get_30d_scorecard(SOON)["buckets"]["bucket_1"]
    assert b1["mean_ret_5d_pct"] is None and b1["mean_alpha_iwm_20d_pct"] is None
    assert b1["closed_signals"] == 0 and b1["win_pct"] is None and b1["avg_r_multiple"] is None
    assert b1["suspect_prices_left_out"] == 1
    # the critic's scorecard carries the same ted_30d block
    ted = ledger.get_scorecard(SOON, cfg=CFG)["ted_30d"]["buckets"]["bucket_1"]
    assert ted["mean_ret_5d_pct"] is None


def test_pending_price_anomaly_leaves_the_means_too(tmp_path: Path) -> None:
    ledger, sid = _void_ledger(tmp_path, closed=False)
    g = grade_row(ledger, sid)
    assert g["grade_flag"] == "price_anomaly" and g["verdict"] == "PENDING"
    assert ledger.get_30d_scorecard(SOON)["buckets"]["bucket_1"]["mean_ret_5d_pct"] is None
    prior = ledger.get_previous_day_accuracy(dt.date.fromisoformat(RUN) + dt.timedelta(days=1))
    assert prior["evaluated_direction_count"] == 0
