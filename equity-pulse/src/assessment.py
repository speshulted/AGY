"""Scheduled & milestone-driven since-inception performance assessment for Equity Pulse.

Runs automatically during daily_scan.py whenever either:
1. A hard-coded milestone checkpoint date arrives (with catch-up on the next scan if missed), OR
2. The post-integration cohort (`antigravity-workflow`, since 2026-12-11) reaches the formal judging
   threshold (`judging_min_closed` closed picks across `judging_min_entry_dates` distinct entry dates).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import statistics
from collections import Counter
from pathlib import Path
from typing import Any

from src.config import DATA_DIR, REPORTS_DIR, UniverseConfig, load_universe_config
from src.ledger.store import SignalLedger

POST_INTEGRATION_MODEL = "antigravity-workflow"
POST_INTEGRATION_START = "2026-12-11"
CLOSED_STATUSES = frozenset({"HIT_TARGET", "STOPPED_OUT", "TIME_EXPIRED"})

# Hard-coded recommended assessment checkpoint dates (catch-up applies on the first scan on/after each date).
ASSESSMENT_CHECKPOINT_DATES: tuple[dict[str, str], ...] = (
    {
        "id": "checkpoint_2027-01-15",
        "date": "2027-01-15",
        "label": "1-Month Post-Integration Checkpoint (Bucket 1 & early Bucket 2 readout)",
    },
    {
        "id": "checkpoint_2027-02-12",
        "date": "2027-02-12",
        "label": "Bucket 2 Full-Horizon Checkpoint (~40 trading days since 2026-12-11)",
    },
    {
        "id": "checkpoint_2027-06-08",
        "date": "2027-06-08",
        "label": "Bucket 3 Full-Horizon Checkpoint (~120 trading days since 2026-12-11)",
    },
)

THRESHOLD_TRIGGER_ID = "milestone_post_integration_20_10"


def default_checkpoint_state_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / "assessment_checkpoints.json"


def load_checkpoint_state(state_path: Path) -> dict[str, Any]:
    if not Path(state_path).exists():
        return {"completed": {}}
    try:
        raw = json.loads(Path(state_path).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("completed"), dict):
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {"completed": {}}


def save_checkpoint_state(state_path: Path, state: dict[str, Any]) -> None:
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def _fetch_all_rows(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sigs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT s.id, s.run_date, s.ticker, s.direction, s.bucket, s.ref_price, s.entry_low, s.entry_high,
                       s.stop_price, s.target_price, s.reward_risk_ratio, s.conviction, s.critic_reviewed,
                       s.setup_hash, s.model_id, s.trigger_type, s.regime, s.horizon_days,
                       g.outcome_status, g.verdict, g.entry_date, g.entry_fill, g.entry_in_zone,
                       g.exit_date, g.exit_fill, g.latest_date, g.latest_price, g.latest_ret,
                       g.bench_ret, g.excess_after_cost, g.market_rel_after_cost, g.cost_per_side,
                       g.max_favorable_excursion, g.max_adverse_excursion, g.grade_flag
                FROM signals s
                LEFT JOIN signal_grades g ON g.signal_id = s.id
                ORDER BY s.run_date, s.id
                """
            ).fetchall()
        ]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        shadow: list[dict[str, Any]] = []
        if {"shadow_signals", "shadow_grades"} <= tables:
            shadow = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT s.id, s.run_date, s.ticker, s.direction, s.bucket,
                           g.outcome_status, g.verdict, g.excess_after_cost, g.market_rel_after_cost
                    FROM shadow_signals s
                    LEFT JOIN shadow_grades g ON g.signal_id = s.id
                    """
                ).fetchall()
            ]
        return sigs, shadow
    finally:
        conn.close()


def _enrich_row(r: dict[str, Any]) -> dict[str, Any]:
    d = dict(r)
    is_long = str(d.get("direction", "LONG")).upper() == "LONG"
    ef = d.get("entry_fill")
    xf = d.get("exit_fill") if d.get("exit_fill") is not None else d.get("latest_price")
    cost = float(d["cost_per_side"]) if d.get("cost_per_side") is not None else 0.006
    raw_ret: float | None = None
    net_ret: float | None = None
    if ef is not None and xf is not None and ef > 0:
        raw_ret = (xf / ef - 1.0) if is_long else (1.0 - xf / ef)
        net_ret = raw_ret - 2.0 * cost
    risk = abs(ef - d["stop_price"]) if (ef is not None and d.get("stop_price") is not None) else None
    r_mult: float | None = None
    if risk and risk > 0 and xf is not None and ef is not None:
        pnl = (xf - ef) if is_long else (ef - xf)
        r_mult = pnl / risk
    judge_metric = (
        d.get("excess_after_cost")
        if is_long
        else (d.get("market_rel_after_cost") if d.get("market_rel_after_cost") is not None else d.get("excess_after_cost"))
    )
    d["calc_raw_ret"] = raw_ret
    d["calc_net_ret"] = net_ret
    d["calc_r"] = r_mult
    d["judge_metric"] = judge_metric
    d["is_post_integration"] = (d.get("model_id") == POST_INTEGRATION_MODEL) or (
        str(d.get("run_date") or "") >= POST_INTEGRATION_START
    )
    return d


def _cohort_stats(grp: list[dict[str, Any]]) -> dict[str, Any]:
    raws = [x["calc_raw_ret"] for x in grp if x["calc_raw_ret"] is not None]
    nets = [x["calc_net_ret"] for x in grp if x["calc_net_ret"] is not None]
    jms = [x["judge_metric"] for x in grp if x["judge_metric"] is not None]
    rs = [x["calc_r"] for x in grp if x["calc_r"] is not None]
    mfes = [x["max_favorable_excursion"] for x in grp if x.get("max_favorable_excursion") is not None]
    wins = [v for v in nets if v > 0]
    losses = [v for v in nets if v < 0]
    pf: float | None = None
    if losses:
        pf = round(sum(wins) / abs(sum(losses)), 2)
    elif wins:
        pf = None  # no losing trades
    return {
        "n": len(grp),
        "filled": len(raws),
        "hit_target": sum(1 for x in grp if x.get("outcome_status") == "HIT_TARGET"),
        "stopped_out": sum(1 for x in grp if x.get("outcome_status") == "STOPPED_OUT"),
        "time_expired": sum(1 for x in grp if x.get("outcome_status") == "TIME_EXPIRED"),
        "raw_wins": sum(1 for v in raws if v > 0),
        "raw_win_pct": round(sum(1 for v in raws if v > 0) / len(raws) * 100.0, 1) if raws else None,
        "mean_raw_pct": round(statistics.mean(raws) * 100.0, 2) if raws else None,
        "mean_net_pct": round(statistics.mean(nets) * 100.0, 2) if nets else None,
        "median_net_pct": round(statistics.median(nets) * 100.0, 2) if nets else None,
        "profit_factor": pf,
        "avg_r": round(statistics.mean(rs), 2) if rs else None,
        "beat_n": sum(1 for v in jms if v > 0) if jms else 0,
        "beat_total": len(jms),
        "beat_pct": round(sum(1 for v in jms if v > 0) / len(jms) * 100.0, 1) if jms else None,
        "mean_excess_pct": round(statistics.mean(jms) * 100.0, 2) if jms else None,
        "median_excess_pct": round(statistics.median(jms) * 100.0, 2) if jms else None,
        "in_zone_n": sum(1 for x in grp if x.get("entry_in_zone") == 1),
        "outside_zone_n": sum(1 for x in grp if x.get("entry_in_zone") == 0),
        "mean_mfe_pct": round(statistics.mean(mfes) * 100.0, 1) if mfes else None,
    }


def check_assessment_due(
    as_of: dt.date,
    ledger: SignalLedger,
    cfg: UniverseConfig | None = None,
    state_path: Path | None = None,
    checkpoints: tuple[dict[str, str], ...] = ASSESSMENT_CHECKPOINT_DATES,
) -> dict[str, Any]:
    """Return due checkpoint triggers (hard-coded dates + post-integration 20-closed/10-date milestone)."""
    config = cfg or load_universe_config()
    sp = state_path or default_checkpoint_state_path()
    state = load_checkpoint_state(sp)
    completed = state.get("completed") or {}

    due: list[dict[str, Any]] = []
    upcoming: list[dict[str, str]] = []

    for cp in checkpoints:
        cid = cp["id"]
        cdate = dt.date.fromisoformat(cp["date"])
        if cid in completed:
            continue
        if as_of >= cdate:
            due.append({"id": cid, "kind": "scheduled_date", "target_date": cp["date"], "label": cp["label"]})
        else:
            upcoming.append({"id": cid, "date": cp["date"], "label": cp["label"]})

    # Post-integration judging threshold check (20 closed picks across 10+ entry dates)
    sigs, _ = _fetch_all_rows(ledger.db_path)
    items = [_enrich_row(r) for r in sigs]
    post_closed = [x for x in items if x["is_post_integration"] and x.get("outcome_status") in CLOSED_STATUSES]
    post_entry_dates = {x["entry_date"] for x in post_closed if x.get("entry_date")}
    n_closed = len(post_closed)
    n_dates = len(post_entry_dates)
    min_closed = int(config.judging_min_closed)
    min_dates = int(config.judging_min_entry_dates)

    if (
        THRESHOLD_TRIGGER_ID not in completed
        and n_closed >= min_closed
        and n_dates >= min_dates
    ):
        due.append(
            {
                "id": THRESHOLD_TRIGGER_ID,
                "kind": "threshold_milestone",
                "target_date": as_of.isoformat(),
                "label": (
                    f"Post-Integration Judging Milestone reached "
                    f"({n_closed}/{min_closed} closed picks across {n_dates}/{min_dates} entry dates)"
                ),
            }
        )

    return {
        "as_of": as_of.isoformat(),
        "due": due,
        "upcoming_dates": upcoming,
        "post_integration_progress": {
            "closed_picks": n_closed,
            "target_closed_picks": min_closed,
            "entry_dates": n_dates,
            "target_entry_dates": min_dates,
            "milestone_completed": THRESHOLD_TRIGGER_ID in completed,
        },
        "completed": completed,
    }


def mark_checkpoints_completed(state_path: Path, triggers: list[dict[str, Any]], run_date: str) -> None:
    if not triggers:
        return
    state = load_checkpoint_state(state_path)
    completed = dict(state.get("completed") or {})
    for t in triggers:
        tid = t.get("id")
        if tid:
            completed[tid] = {"completed_on": run_date, "label": t.get("label", "")}
    state["completed"] = completed
    save_checkpoint_state(state_path, state)


def build_performance_assessment(
    as_of: dt.date,
    ledger: SignalLedger,
    cfg: UniverseConfig | None = None,
    triggers: list[dict[str, Any]] | None = None,
    upcoming_dates: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Compute full since-inception and post-integration performance assessment from signal_ledger.db."""
    config = cfg or load_universe_config()
    scorecard = ledger.get_scorecard(as_of, cfg=config)
    raw_sigs, raw_shadow = _fetch_all_rows(ledger.db_path)
    items = [_enrich_row(r) for r in raw_sigs]

    closed = [x for x in items if x.get("outcome_status") in CLOSED_STATUSES]
    open_items = [x for x in items if x.get("outcome_status") == "OPEN"]
    post_all = [x for x in items if x["is_post_integration"]]
    post_closed = [x for x in closed if x["is_post_integration"]]
    post_open = [x for x in open_items if x["is_post_integration"]]
    legacy_closed = [x for x in closed if not x["is_post_integration"]]
    legacy_open = [x for x in open_items if not x["is_post_integration"]]
    stopped = [x for x in closed if x.get("outcome_status") == "STOPPED_OUT"]
    gap_exits = [
        x
        for x in closed
        if x.get("entry_fill") is not None
        and x.get("exit_fill") is not None
        and abs(float(x["entry_fill"]) - float(x["exit_fill"])) < 1e-6
    ]

    # Shadow (screen-alone) closed comparison
    sh_closed = [r for r in raw_shadow if r.get("outcome_status") in CLOSED_STATUSES]
    sh_jms = [
        (r["excess_after_cost"] if r["direction"] == "LONG" else (r["market_rel_after_cost"] if r["market_rel_after_cost"] is not None else r["excess_after_cost"]))
        for r in sh_closed
    ]
    sh_jms = [v for v in sh_jms if v is not None]

    by_net = sorted(closed, key=lambda x: x["calc_net_ret"] if x["calc_net_ret"] is not None else -999.0, reverse=True)

    def _brief_pick(x: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_date": x["run_date"],
            "ticker": x["ticker"],
            "direction": x["direction"],
            "bucket": x["bucket"],
            "status": x.get("outcome_status"),
            "entry_fill": x.get("entry_fill"),
            "exit_or_latest": x.get("exit_fill") if x.get("exit_fill") is not None else x.get("latest_price"),
            "net_pct": round(x["calc_net_ret"] * 100.0, 2) if x["calc_net_ret"] is not None else None,
            "raw_pct": round(x["calc_raw_ret"] * 100.0, 2) if x["calc_raw_ret"] is not None else None,
            "excess_pct": round(x["judge_metric"] * 100.0, 2) if x["judge_metric"] is not None else None,
            "r_multiple": round(x["calc_r"], 2) if x["calc_r"] is not None else None,
            "in_zone": x.get("entry_in_zone"),
        }

    return {
        "as_of": as_of.isoformat(),
        "triggers": triggers or [],
        "upcoming_dates": upcoming_dates or [],
        "coverage": {
            "total_signals": len(items),
            "inception_date": items[0]["run_date"] if items else None,
            "latest_run_date": items[-1]["run_date"] if items else None,
            "run_dates": len({x["run_date"] for x in items}),
            "long_count": sum(1 for x in items if x["direction"] == "LONG"),
            "short_count": sum(1 for x in items if x["direction"] == "SHORT"),
            "status_counts": dict(Counter(x.get("outcome_status") or "UNGRADED" for x in items)),
            "verdict_counts": dict(Counter(x.get("verdict") or "NONE" for x in items)),
        },
        "closed": {
            "all": _cohort_stats(closed),
            "long": _cohort_stats([x for x in closed if x["direction"] == "LONG"]),
            "short": _cohort_stats([x for x in closed if x["direction"] == "SHORT"]),
            "bucket_1": _cohort_stats([x for x in closed if x["bucket"] == 1]),
            "bucket_2": _cohort_stats([x for x in closed if x["bucket"] == 2]),
            "bucket_3": _cohort_stats([x for x in closed if x["bucket"] == 3]),
            "bucket_4": _cohort_stats([x for x in closed if x["bucket"] == 4]),
            "legacy": _cohort_stats(legacy_closed),
            "post_integration": _cohort_stats(post_closed),
        },
        "open_mtm": {
            "all": _cohort_stats(open_items),
            "long": _cohort_stats([x for x in open_items if x["direction"] == "LONG"]),
            "short": _cohort_stats([x for x in open_items if x["direction"] == "SHORT"]),
            "legacy": _cohort_stats(legacy_open),
            "post_integration": _cohort_stats(post_open),
        },
        "combined": {
            "all": _cohort_stats(items),
            "long": _cohort_stats([x for x in items if x["direction"] == "LONG"]),
            "short": _cohort_stats([x for x in items if x["direction"] == "SHORT"]),
        },
        "post_integration_progress": {
            "total": len(post_all),
            "closed": len(post_closed),
            "entry_dates": len({x["entry_date"] for x in post_closed if x.get("entry_date")}),
            "target_closed": int(config.judging_min_closed),
            "target_entry_dates": int(config.judging_min_entry_dates),
        },
        "execution_diagnostics": {
            "filled_total": sum(1 for x in items if x.get("entry_fill") is not None),
            "in_zone_n": sum(1 for x in items if x.get("entry_in_zone") == 1),
            "outside_zone_n": sum(1 for x in items if x.get("entry_in_zone") == 0),
            "gap_instant_exits": [_brief_pick(x) for x in gap_exits],
            "stopped_out_mean_mfe_pct": _cohort_stats(stopped)["mean_mfe_pct"],
        },
        "shadow_baseline": {
            "total_shadow": len(raw_shadow),
            "closed_n": len(sh_closed),
            "beat_n": sum(1 for v in sh_jms if v > 0),
            "mean_excess_pct": round(statistics.mean(sh_jms) * 100.0, 2) if sh_jms else None,
        },
        "top_closed_winners": [_brief_pick(x) for x in by_net[:5] if (x["calc_net_ret"] or 0) > 0],
        "top_closed_losers": [_brief_pick(x) for x in by_net[-5:][::-1] if (x["calc_net_ret"] or 0) < 0],
        "scorecard_buckets": {
            bk: {
                "n_closed": bv.get("n_closed"),
                "pct_beat": bv.get("pct_beat"),
                "mean_excess_pct": round(bv["mean_excess"] * 100.0, 2) if bv.get("mean_excess") is not None else None,
                "critic_line": bv.get("critic_line"),
            }
            for bk, bv in (scorecard.get("buckets") or {}).items()
        },
    }


def _fmt_pct(v: float | None) -> str:
    return f"{v:+.2f}%" if v is not None else "n/a"


def render_assessment_markdown(data: dict[str, Any], standalone: bool = False) -> str:
    """Render verified assessment JSON to plain-English Markdown (no ### card headers)."""
    cov = data["coverage"]
    cl = data["closed"]
    op = data["open_mtm"]
    cb = data["combined"]
    prog = data["post_integration_progress"]
    diag = data["execution_diagnostics"]
    sh = data["shadow_baseline"]

    lines: list[str] = []
    if standalone:
        lines.append(f"# Equity Pulse Performance Assessment — {data['as_of']}\n")

    if data.get("triggers"):
        trig_txt = "; ".join(t.get("label") or t.get("id", "") for t in data["triggers"])
        lines.append(f"- **Milestone Trigger**: {trig_txt}")
    else:
        lines.append(f"- **Assessment Snapshot**: On-demand baseline run as of {data['as_of']}.")

    lines.append(
        f"- **Since-Inception Coverage**: {cov['total_signals']} picks across {cov['run_dates']} brief days "
        f"({cov['inception_date']} to {cov['latest_run_date']}; {cov['long_count']} Long, {cov['short_count']} Short). "
        f"Closed: {cl['all']['n']} ({cl['all']['hit_target']} hit target, {cl['all']['stopped_out']} stopped out, "
        f"{cl['all']['time_expired']} time expired); Open: {op['all']['n']}."
    )
    cl_all = cl["all"]
    lines.append(
        f"- **Closed Picks vs IWM (After Costs)**: Beat IWM {cl_all['beat_n']}/{cl_all['beat_total']} "
        f"({cl_all['beat_pct'] if cl_all['beat_pct'] is not None else 'n/a'}%), "
        f"mean excess {_fmt_pct(cl_all['mean_excess_pct'])}, mean net return {_fmt_pct(cl_all['mean_net_pct'])}, "
        f"profit factor {cl_all['profit_factor'] if cl_all['profit_factor'] is not None else 'n/a'}."
    )
    lines.append(
        f"- **Long vs Short (All {cb['all']['filled']} Filled Picks, Closed + Open MTM)**: "
        f"Longs ({cb['long']['filled']} filled): {cb['long']['raw_wins']}/{cb['long']['filled']} positive "
        f"({cb['long']['raw_win_pct']}%), mean net {_fmt_pct(cb['long']['mean_net_pct'])}, PF {cb['long']['profit_factor']}. "
        f"Shorts ({cb['short']['filled']} filled, paper only): {cb['short']['raw_wins']}/{cb['short']['filled']} positive "
        f"({cb['short']['raw_win_pct']}%), mean net {_fmt_pct(cb['short']['mean_net_pct'])}, PF {cb['short']['profit_factor']}."
    )
    lines.append(
        f"- **Post-Integration Cohort (since {POST_INTEGRATION_START})**: "
        f"{prog['closed']}/{prog['target_closed']} closed picks across "
        f"{prog['entry_dates']}/{prog['target_entry_dates']} entry dates toward the judging rule. "
        f"Closed: {cl['post_integration']['n']} (mean excess {_fmt_pct(cl['post_integration']['mean_excess_pct'])}). "
        f"Open MTM: {op['post_integration']['filled']} filled, "
        f"{op['post_integration']['raw_wins']}/{op['post_integration']['filled']} positive, "
        f"mean raw {_fmt_pct(op['post_integration']['mean_raw_pct'])}."
    )
    lines.append(
        f"- **Screen-Alone Shadow Baseline**: {sh['closed_n']} closed shadow picks "
        f"({sh['beat_n']}/{sh['closed_n']} beat IWM, mean excess {_fmt_pct(sh['mean_excess_pct'])})."
    )
    out_pct = (
        round(diag["outside_zone_n"] / diag["filled_total"] * 100.0, 1) if diag["filled_total"] else 0.0
    )
    lines.append(
        f"- **Fill & Stop Diagnostics**: {diag['outside_zone_n']}/{diag['filled_total']} filled picks ({out_pct}%) "
        f"opened outside the Entry Zone, including {len(diag['gap_instant_exits'])} gap-open instant exits. "
        f"Stopped-out picks averaged {diag['stopped_out_mean_mfe_pct']}% max favorable move before stopping out."
    )

    lines.append("")
    lines.append("**Bucket Scorecard Readings (Closed Picks)**")
    for b_idx, bk in ((1, "bucket_1"), (2, "bucket_2"), (3, "bucket_3"), (4, "bucket_4")):
        bs = cl[bk]
        sb = (data.get("scorecard_buckets") or {}).get(bk) or {}
        lines.append(
            f"- **Bucket {b_idx}**: {bs['n']} closed ({bs['hit_target']} target, {bs['stopped_out']} stop, "
            f"{bs['time_expired']} expired) | Mean net {_fmt_pct(bs['mean_net_pct'])} | "
            f"Mean excess {_fmt_pct(bs['mean_excess_pct'])} | {sb.get('critic_line') or 'n/a'}"
        )

    if data.get("top_closed_winners"):
        lines.append("")
        lines.append("**Top Closed Winners**")
        for w in data["top_closed_winners"]:
            lines.append(
                f"- {w['ticker']} ({w['direction']} B{w['bucket']}, {w['run_date']}): "
                f"net {_fmt_pct(w['net_pct'])}, excess {_fmt_pct(w['excess_pct'])} ({w['status']})"
            )

    if data.get("top_closed_losers"):
        lines.append("")
        lines.append("**Largest Closed Losers**")
        for lo in data["top_closed_losers"]:
            lines.append(
                f"- {lo['ticker']} ({lo['direction']} B{lo['bucket']}, {lo['run_date']}): "
                f"net {_fmt_pct(lo['net_pct'])}, excess {_fmt_pct(lo['excess_pct'])} ({lo['status']})"
            )

    if data.get("upcoming_dates"):
        nxt = ", ".join(f"{u['date']} ({u['label']})" for u in data["upcoming_dates"])
        lines.append("")
        lines.append(f"- **Next Scheduled Checkpoints**: {nxt}.")

    return "\n".join(lines) + "\n"


def run_assessment_checkpoint(
    as_of: dt.date,
    ledger: SignalLedger,
    cfg: UniverseConfig | None = None,
    data_dir: Path | None = None,
    reports_dir: Path | None = None,
    if_due: bool = True,
    force: bool = False,
    out_md: Path | None = None,
    out_json: Path | None = None,
) -> dict[str, Any]:
    """Check milestone dates/thresholds and write assessment reports when due (or forced)."""
    d_dir = Path(data_dir) if data_dir else DATA_DIR
    r_dir = Path(reports_dir) if reports_dir else REPORTS_DIR
    state_path = default_checkpoint_state_path(d_dir)
    due_info = check_assessment_due(as_of, ledger, cfg=cfg, state_path=state_path)

    if if_due and not force and not due_info["due"]:
        return {
            "ran": False,
            "as_of": as_of.isoformat(),
            "due": [],
            "upcoming_dates": due_info["upcoming_dates"],
            "post_integration_progress": due_info["post_integration_progress"],
        }

    assessment = build_performance_assessment(
        as_of,
        ledger,
        cfg=cfg,
        triggers=due_info["due"],
        upcoming_dates=due_info["upcoming_dates"],
    )
    json_path = Path(out_json) if out_json else (d_dir / f"assessment_{as_of.isoformat()}.json")
    md_report_path = r_dir / f"assessment_{as_of.isoformat()}.md"
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_report_path.parent.mkdir(parents=True, exist_ok=True)

    json_path.write_text(json.dumps(assessment, indent=2, default=str), encoding="utf-8")
    md_report_path.write_text(render_assessment_markdown(assessment, standalone=True), encoding="utf-8")

    if out_md:
        Path(out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(out_md).write_text(render_assessment_markdown(assessment, standalone=False), encoding="utf-8")

    # Mark only actually due triggers as completed (a --force baseline run does not consume future dates)
    if due_info["due"]:
        mark_checkpoints_completed(state_path, due_info["due"], as_of.isoformat())

    return {
        "ran": True,
        "as_of": as_of.isoformat(),
        "triggers": due_info["due"],
        "markdown_path": str(md_report_path),
        "section_path": str(out_md) if out_md else None,
        "json_path": str(json_path),
        "upcoming_dates": due_info["upcoming_dates"],
        "post_integration_progress": due_info["post_integration_progress"],
    }
