"""Self-check of the daily pipeline: run record, freshness, funnel, budget, grading and publish checks.

Pure functions over data already on disk (runs.jsonl, llm_calls.jsonl, the ledger). `evaluate` reads
nothing from the network and writes nothing, so `run_daily.py --check` and the automatic strip on
every page share one implementation.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.config import UniverseConfig
from src.ledger.store import SignalLedger

NY = ZoneInfo("America/New_York")
OK_OUTCOMES = {"brief", "screen_empty", "all_rejected", "rerender"}
FULL_RUN_OUTCOMES = {"brief", "screen_empty", "all_rejected", "budget", "failed_checks", "error", "render_error"}
FRESH_AFTER = dt.time(8, 30)


@dataclass
class Check:
    num: int
    status: str  # PASS | FAIL | INFO
    text: str

    def line(self) -> str:
        if self.status == "FAIL":
            return f"FAIL {self.text}"
        return f"{self.status} {self.text}" if self.status == "INFO" else f"PASS {self.text}"


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not Path(path).exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def prev_weekday(d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def expected_day(now_et: dt.datetime) -> dt.date:
    """Today from 08:30 ET on a weekday, else the previous weekday."""
    today = now_et.date()
    if today.weekday() < 5:
        return today if now_et.time() >= FRESH_AFTER else prev_weekday(today)
    d = today
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def last_weekdays(end: dt.date, n: int) -> list[dt.date]:
    days: list[dt.date] = []
    d = end
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    while len(days) < n:
        days.append(d)
        d = prev_weekday(d)
    return sorted(days)


def newest_line(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not runs:
        return None
    return max(enumerate(runs), key=lambda p: (str(p[1].get("run_date", "")), p[0]))[1]


def full_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # A `finalizing` row is a run killed while writing its page: it says nothing about what the run found.
    return [r for r in runs if r.get("outcome") in FULL_RUN_OUTCOMES and not r.get("finalizing")]


def _calls_for_date(calls: list[dict[str, Any]], run_date: str) -> tuple[int, float]:
    # On-demand (--manual) calls are logged but sit outside the scheduled run's daily caps.
    mine = [c for c in calls if c.get("run_date") == run_date and c.get("kind") != "manual"]
    return len(mine), sum(float(c.get("total_cost_usd") or 0.0) for c in mine)


def evaluate(
    now_et: dt.datetime,
    runs: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    cfg: UniverseConfig,
    ledger: SignalLedger | None = None,
    lock_path: Path | None = None,
    life_index: Path | None = None,
    local_index: Path | None = None,
    include: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
    probe_schtasks: bool = False,
) -> list[Check]:
    """Run the numbered checks (spec step 10) and return one Check per number in `include`."""
    out: list[Check] = []
    exp = expected_day(now_et)
    newest = newest_line(runs)

    def add(num: int, ok: bool, good: str, bad: str, status_if_bad: str = "FAIL") -> None:
        if num in include:
            out.append(Check(num, "PASS" if ok else status_if_bad, good if ok else bad))

    # 1. newest run is on or after the expected day
    if newest is None:
        add(1, False, "", "No run has been recorded yet, so there is no brief.")
    else:
        newest_date = dt.date.fromisoformat(str(newest["run_date"]))
        add(1, newest_date >= exp, f"The newest run is {newest_date}, as fresh as expected ({exp}).",
            f"The newest run is {newest_date}, but a brief for {exp} should exist by now.")

    # 2. outcome of the newest run
    if newest is not None:
        outcome = str(newest.get("outcome"))
        add(2, outcome in OK_OUTCOMES, f"The newest run ended as '{outcome}'.",
            f"The newest run ({newest['run_date']}) ended as '{outcome}', not a finished brief.")
    elif 2 in include:
        out.append(Check(2, "FAIL", "There is no run to read an outcome from."))

    # 3. no weekday among the last 10 without a run line, counting from the start date
    if 3 in include:
        if not runs:
            out.append(Check(3, "FAIL", "There are no run lines at all."))
        else:
            start = min(dt.date.fromisoformat(str(r["run_date"])) for r in runs)
            have = {str(r["run_date"]) for r in runs}
            missing = [d for d in last_weekdays(exp, 10) if d >= start and d.isoformat() not in have]
            add(3, not missing, "Every weekday since the start has a run line.",
                "No run line for " + ", ".join(d.isoformat() for d in missing) + ".")

    # 4. lock absent or under 2 hours old
    if 4 in include:
        if lock_path is None or not Path(lock_path).exists():
            out.append(Check(4, "PASS", "No run lock is held."))
        else:
            age_h = (time.time() - Path(lock_path).stat().st_mtime) / 3600.0
            add(4, age_h < 2.0, "The run lock is recent.", f"The run lock is {age_h:.1f} hours old, so a run may be stuck.")

    # 5. that day's logged calls and spend within the caps
    if 5 in include:
        target = str(newest["run_date"]) if newest else exp.isoformat()
        n, spent = _calls_for_date(calls, target)
        ok = n <= cfg.llm_daily_call_cap and spent <= cfg.llm_daily_cost_cap_usd + 1e-9
        add(5, ok, f"{target}: {n} calls, ${spent:.2f}, inside the daily caps.",
            f"{target}: {n} calls and ${spent:.2f} are over the daily caps ({cfg.llm_daily_call_cap} calls, ${cfg.llm_daily_cost_cap_usd:.2f}).")

    # 6. tickers with bars at least 50% of the universe in the newest full run
    if 6 in include:
        fulls = [r for r in full_runs(runs) if r.get("universe") and r.get("with_bars") is not None]
        if not fulls:
            out.append(Check(6, "INFO", "No full run has a universe count yet."))
        else:
            r = newest_line(fulls)
            assert r is not None
            frac = float(r["with_bars"]) / float(r["universe"])
            add(6, frac >= 0.5, f"{r['with_bars']} of {r['universe']} stocks had prices in the newest full run.",
                f"Only {r['with_bars']} of {r['universe']} stocks had prices in the newest full run ({r['run_date']}).")

    # 7. the last N full runs are not all screen_empty and not all all_rejected
    if 7 in include:
        fulls = sorted(full_runs(runs), key=lambda r: str(r.get("run_date")))[-cfg.selfcheck_dry_runs:]
        outcomes = [r.get("outcome") for r in fulls]
        dry = len(fulls) >= cfg.selfcheck_dry_runs and len(set(outcomes)) == 1 and outcomes[0] in ("screen_empty", "all_rejected")
        word = "the screen passed nothing" if outcomes and outcomes[0] == "screen_empty" else "the critic rejected everything"
        add(7, not dry, "Recent runs are not all empty.",
            f"The last {cfg.selfcheck_dry_runs} runs all ended with no picks ({word}); treat the pipeline as broken until shown otherwise.")

    # 8. no signal overdue, no price_anomaly, newest run's grade-ledger succeeded
    if 8 in include:
        problems: list[str] = []
        if ledger is not None:
            rep = ledger.pending_report(now_et.date(), cfg)
            if rep["overdue"]:
                problems.append("picks still PENDING well past their horizon: " + ", ".join(rep["overdue"]))
            if rep["anomalies"]:
                problems.append("prices look re-stated for " + ", ".join(rep["anomalies"]) + " (held PENDING)")
        if newest is not None and newest.get("grade_ok") is False:
            problems.append("grades were not updated today")
        joined = "; ".join(problems)
        add(8, not problems, "Grading is up to date.", joined[:1].upper() + joined[1:] + ".")

    # 9. Life OS copy identical to the local page
    if 9 in include:
        if life_index is None or local_index is None or not Path(life_index).parent.parent.exists():
            out.append(Check(9, "INFO", "No Life OS folder to compare."))
        elif not Path(life_index).exists() or not Path(local_index).exists():
            out.append(Check(9, "FAIL", "The Life OS page or the local page is missing."))
        else:
            same = Path(life_index).read_bytes() == Path(local_index).read_bytes()
            add(9, same, "The Life OS page matches the local page.", "The Life OS page differs from the local page.")

    # 10. scheduled task
    if 10 in include:
        if not probe_schtasks:
            out.append(Check(10, "INFO", "Scheduled task not probed."))
        else:
            try:
                res = subprocess.run(["schtasks", "/query", "/tn", "equity-pulse-daily", "/fo", "LIST"],
                                     capture_output=True, text=True, timeout=30)
                if res.returncode != 0:
                    # INFO only before the first scheduled run; once one has run, a missing task means no brief.
                    # a line from before the kind field existed counts as scheduled (as the caps treat it)
                    if any(r.get("kind", "scheduled") == "scheduled" for r in runs):
                        out.append(Check(10, "FAIL", "The scheduled task equity-pulse-daily is missing, so no brief will run."))
                    else:
                        out.append(Check(10, "INFO", "The scheduled task equity-pulse-daily is not registered yet."))
                elif "Disabled" in res.stdout:
                    out.append(Check(10, "FAIL", "The scheduled task equity-pulse-daily is disabled."))
                else:
                    out.append(Check(10, "PASS", "The scheduled task equity-pulse-daily is enabled."))
            except (OSError, subprocess.SubprocessError):
                out.append(Check(10, "INFO", "Could not query the scheduled task."))

    # 11. SEC contact address (ingest refuses to run without it)
    if 11 in include:
        from src.config import MissingSecUserAgent, require_sec_user_agent

        try:
            require_sec_user_agent()
            out.append(Check(11, "PASS", "SEC contact address is set."))
        except MissingSecUserAgent as exc:
            out.append(Check(11, "FAIL", str(exc)))
    return sorted(out, key=lambda c: c.num)


def weekday_words(
    runs: list[dict[str, Any]],
    end: dt.date,
    n: int = 10,
) -> list[tuple[str, str]]:
    """The last n weekdays as (date, word): brief / no setups / no data / stopped / missed."""
    by_date: dict[str, dict[str, Any]] = {}
    for r in runs:
        if r.get("outcome") == "rerender":
            by_date.setdefault(str(r["run_date"]), r)
            continue
        by_date[str(r["run_date"])] = r
    words = {
        "brief": "brief", "screen_empty": "no setups", "all_rejected": "no setups", "outage": "no data",
        "error": "stopped", "render_error": "stopped", "budget": "stopped", "failed_checks": "stopped",
        "rerender": "brief",
    }
    out: list[tuple[str, str]] = []
    for d in last_weekdays(end, n):
        r = by_date.get(d.isoformat())
        out.append((d.isoformat(), words.get(str(r.get("outcome")), "missed") if r else "missed"))
    return out
