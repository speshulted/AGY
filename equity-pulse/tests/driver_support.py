"""Shared helpers: run `run_daily.py` as a subprocess on temp folders with fake LLM / ingest / screen commands."""

from __future__ import annotations

import html as html_lib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

PIPE = Path(__file__).resolve().parent.parent
PY = sys.executable
TESTS = Path(__file__).resolve().parent


def candidate(ticker: str, direction: str = "LONG", bucket: int = 1, ref: float = 100.0) -> dict[str, Any]:
    long_ = direction == "LONG"
    return {
        "ticker": ticker, "bucket": bucket, "horizon": {1: "1-5d", 2: "2-8w", 3: "1-6m+"}[bucket], "direction": direction,
        "score": 80.0, "market_cap": 1_000_000_000.0, "rvol_20d": 2.5, "is_micro_cap": False,
        "reasons": ["RVOL20=2.50x", "Breakout"], "warnings": [], "sec_urls": [], "metrics": {"as_of": "2026-11-30", "avg_dollar_vol_20d": 250_000_000.0},
        "ref_price": ref, "entry_low": round(ref * 0.99, 2), "entry_high": round(ref * 1.01, 2),
        "stop_price": round(ref * (0.95 if long_ else 1.05), 2), "target_price": round(ref * (1.12 if long_ else 0.88), 2),
        "reward_risk_ratio": 2.4,
    }


def candidates_payload(items: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, list] = {"bucket_1": [], "bucket_2": [], "bucket_3": []}
    for c in items:
        buckets[f"bucket_{c['bucket']}"].append(c)
    return {"run_date": "x", "macro": {"choppy_regime": False}, "previous_day_accuracy": {}, "scorecard": {},
            "stats": {"total_loaded": 100, "passed_universe": 10, "rejected": {}}, "buckets": buckets}


DEFAULT_ITEMS = [candidate("AAAA"), candidate("BBBB", ref=40.0), candidate("SSSS", "SHORT", ref=50.0)]


class Env:
    """A temp world for one driver run: data, reports, life-os homebase, fake commands."""

    def __init__(self, tmp: Path, items: list[dict[str, Any]] | None = None, today: str = "2026-12-02", with_lifeos: bool = True) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        self.data = tmp / "data"
        self.reports = tmp / "reports"
        self.home = tmp / "home"
        self.today = today
        self.fake_log = tmp / "fake_claude_calls.log"
        self.cands_file = tmp / "fixture_candidates.json"
        self.cands_file.write_text(json.dumps(candidates_payload(DEFAULT_ITEMS if items is None else items)), encoding="utf-8")
        self.data.mkdir(parents=True, exist_ok=True)
        if with_lifeos:
            self.home.mkdir(parents=True, exist_ok=True)
        fp = str(TESTS / "fake_pipeline.py")
        self.env = os.environ.copy()
        self.env.update({
            "EP_DATA_DIR": str(self.data), "EP_REPORTS_DIR": str(self.reports), "EP_LIFEOS_HOMEBASE": str(self.home),
            "EP_NO_ENRICH": "1", "EP_TODAY": today, "EP_LLM_COST_CAP_USD": "0.50", "EP_LLM_CALL_CAP": "4", "EP_COLD_ESTIMATE_USD": "0.10",
            "EP_FALLBACK_RESERVE_SECONDS": "2", "EP_MIN_CALL_SECONDS": "1", "FAKE_CANDIDATES_FILE": str(self.cands_file), "FAKE_CLAUDE_LOG": str(self.fake_log),
            "EP_CLAUDE_CMD": json.dumps([PY, str(TESTS / "fake_claude.py")]),
            "EP_INGEST_CMD": json.dumps([PY, fp, "ingest"]),
            "EP_SCREEN_CMD": json.dumps([PY, fp, "screen", "--date", today]),
            "EP_GRADE_CMD": json.dumps([PY, fp, "grade"]),
            "FAKE_INGEST_JSON": json.dumps({"universe_scanned": 100, "pass1_ohlcv_loaded": 95, "iwm_as_of": "2026-12-01"}),
        })
        for k in ("EP_NOW", "EP_FORCE_FEED_FAIL", "EP_FORCE_RENDER_FAIL", "FAKE_CLAUDE_MODE", "FAKE_INGEST_EXIT",
                  "FAKE_SCREEN_EXIT", "FAKE_GRADE_EXIT"):
            self.env.pop(k, None)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        e = dict(self.env)
        e.update(env)
        return subprocess.run([PY, str(PIPE / "run_daily.py"), *args], capture_output=True, text=True, env=e,
                              cwd=str(PIPE), timeout=300)

    # -- inspection -------------------------------------------------------------------------------------------
    def jsonl(self, name: str) -> list[dict[str, Any]]:
        p = self.data / name
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []

    def fake_calls(self) -> int:
        return len(list(self.fake_log.glob("*.call"))) if self.fake_log.exists() else 0

    def count(self, table: str) -> int:
        db = self.data / "signal_ledger.db"
        if not db.exists():
            return 0
        with sqlite3.connect(db) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def page(self, name: str = "index.html") -> str:
        return html_lib.unescape((self.reports / name).read_text(encoding="utf-8"))

    def write_calls(self, rows: list[dict[str, Any]]) -> None:
        with (self.data / "llm_calls.jsonl").open("a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
