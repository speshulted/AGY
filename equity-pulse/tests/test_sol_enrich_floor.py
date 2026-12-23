"""Sol audit 2026-12-03 finding 6 and its re-audit: the enrichment floor (120 names) is cut only when enriching the
next name plus the work still to come after enrichment would run ingest past its stage limit (which kills the run
with no brief). Boundary tests at the re-audit's numbers: Pass 1 used 2 of 35 min, 120 names at 15.5 s (31 min),
1 min of work after enrichment. No network."""

from __future__ import annotations

import json
import time

from src.ingest import macro_earnings as me
from tests.test_data_side_fixes import _ohlcv

PER_TICKER = 15.5


class _Clock:  # moves only when a ticker is worked on
    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t


def _run(monkeypatch, tmp_path, n: int, left_sec: float, post_sec: float = 60.0) -> tuple:
    from src import cli
    from src.ingest.market_data import MarketCacheStore, compute_ohlcv_metrics

    tickers = [f"T{i:03d}" for i in range(n)]
    base = compute_ohlcv_metrics("AAA", _ohlcv(last="2026-12-02"))
    snaps = {t: base for t in tickers + ["IWM", "SPY"]}
    clock = _Clock()

    class FakeSec:
        def fetch_ticker_sec_profile(self, ticker, **kw):
            clock.t += PER_TICKER  # one name's enrichment
            return {"cik": 1, "has_sec_filings": True, "form4_transactions": [], "eight_k_events": [],
                    "dilution": {}, "sec_urls": [], "fundamentals": {}}

    db = MarketCacheStore(tmp_path / "cache.db")
    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "SecEdgarClient", FakeSec)
    monkeypatch.setattr(cli, "MarketCacheStore", lambda: db)
    monkeypatch.setattr(cli, "fetch_recent_finra_regsho", lambda *a, **k: [])
    monkeypatch.setattr(cli, "fetch_recent_sec_ftd", lambda *a, **k: {})  # no network, no write to the real data dir
    monkeypatch.setattr(cli, "fetch_recent_finra_ats", lambda *a, **k: {})  # no network, no write to the real data dir
    monkeypatch.setattr(cli, "fetch_batch_market_snapshots", lambda ts: snaps)
    monkeypatch.setattr(cli, "_build_yf_session", lambda: None)
    monkeypatch.setattr(cli, "fetch_finnhub_calendar_bulk", lambda as_of: None)
    monkeypatch.setattr(cli, "fetch_eps_revision", lambda sym, session=None: me.classify_eps_trend({}))
    monkeypatch.setattr(cli, "fetch_macro_context", lambda **kw: me.MacroContext(as_of="2026-12-03"))
    monkeypatch.setattr(cli, "_post_enrich_estimate", lambda *a: post_sec, raising=False)
    monkeypatch.setenv("FINNHUB_API_KEY", "")
    monkeypatch.setenv("EP_INGEST_STAGE_DEADLINE", str(time.time() + left_sec))
    args = cli.build_parser().parse_args(["ingest", "--date", "2026-12-03", "--tickers", ",".join(tickers),
                                          "--skip-options", "--pass2-budget-sec", str(15 * 60)])
    return args, cli


def _ingest(monkeypatch, tmp_path, capsys, **kw) -> dict:
    args, cli = _run(monkeypatch, tmp_path, **kw)
    assert cli.cmd_ingest(args) == 0
    return json.loads(capsys.readouterr().out)


def test_the_full_floor_is_enriched_when_it_fits_the_stage(monkeypatch, tmp_path, capsys) -> None:
    # 33 min left after Pass 1: 31 min of enrichment + 1 min after it = 32 min, it fits, so all 120 are enriched
    # (the old 5-min margin stopped at ingest minute 30, about 12 names short).
    out = _ingest(monkeypatch, tmp_path, capsys, n=120, left_sec=33 * 60)
    assert out["ingested_tickers"] == 120 and out["pass2_floor_shortfall"] == 0
    assert out["pass2_cut_by_time_budget"] == 0


def test_the_floor_is_cut_only_where_the_next_name_would_overrun(monkeypatch, tmp_path, capsys) -> None:
    # 31.5 min left: name k starts at 15.5k s; it is skipped once 15.5k + 15.5 + 60 > 1890, i.e. from k = 118.
    out = _ingest(monkeypatch, tmp_path, capsys, n=120, left_sec=31.5 * 60)
    assert out["ingested_tickers"] == 118 and out["pass2_floor_shortfall"] == 2
    assert out["pass2_cut_by_time_budget"] == 2


def test_the_driver_tells_ingest_when_its_stage_ends(tmp_path) -> None:
    import run_daily as rd
    from tests.driver_support import PY, Env

    w = Env(tmp_path)
    seen = tmp_path / "deadline_seen.txt"
    probe = tmp_path / "probe_ingest.py"  # a fake ingest that saves the deadline it was handed
    probe.write_text("import json, os, pathlib\n"
                     "pathlib.Path(os.environ['PROBE_OUT']).write_text(os.environ.get('EP_INGEST_STAGE_DEADLINE', ''))\n"
                     "print(json.dumps({'universe_scanned': 100, 'pass1_ohlcv_loaded': 95, 'iwm_as_of': '2026-12-01'}))\n",
                     encoding="utf-8")
    before = time.time()
    assert w.run(EP_INGEST_CMD=json.dumps([PY, str(probe)]), PROBE_OUT=str(seen)).returncode == 0
    after = time.time()
    got = float(seen.read_text())
    # cold start: ingest's own 35-min limit from the stage's start (the run deadline is further away)
    assert before + rd.INGEST_TIMEOUT - 5 <= got <= after + rd.INGEST_TIMEOUT + 5


def test_post_enrich_estimate_uses_measured_runs_else_the_stated_constant(tmp_path, monkeypatch) -> None:
    from src import cli

    runs = tmp_path / "runs.jsonl"
    assert cli._post_enrich_estimate(runs) == cli.POST_ENRICH_DEFAULT_SEC
    runs.write_text("".join(json.dumps(r) + "\n" for r in (
        {"stage_seconds": {"screen": 40.0}, "pass2_post_seconds": 5.0},
        {"stage_seconds": {"screen": 100.0}, "pass2_post_seconds": 10.0},
        {"stage_seconds": {"ingest": 900.0}},
    )), encoding="utf-8")
    assert cli._post_enrich_estimate(runs) == 110.0  # the slowest measured screen + macro step
