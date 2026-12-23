"""Pure local read-only Quarterly Factor Attribution engine over `signal_ledger.db`.

Zero network calls. Joins closed graded signals in `signal_ledger.db` with archived
`data/candidates_YYYY-MM-DD.json` snapshots (when available) to measure win rate,
mean/median excess return, profit factor, and expectancy by:
- Bucket (1 Breakouts, 2 Swings, 3 Fundamentals, 4 ETFs)
- Direction (LONG vs SHORT)
- Market Regime (CALM vs CHOPPY)
- Signal Tags (insider_buy, pead, ats_spike, gex_present, lazy_prices_alert,
  beat_streak_3plus, activist_13d, eps_rev_up)
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from statistics import median
from typing import Any

from src.config import DATA_DIR, LEDGER_DB_PATH

BUCKET_LABELS = {
    1: "Bucket 1 (Breakouts)",
    2: "Bucket 2 (Swings)",
    3: "Bucket 3 (Fundamentals)",
    4: "Bucket 4 (ETFs)",
}

CLOSED_VERDICTS = ("WIN", "LOSS", "TIME_EXIT", "STOP_HIT", "TARGET_HIT")
EXCLUDED_VERDICTS = {"PENDING", "NO_ENTRY", "VOID", ""}


def _extract_candidate_tags(cand: dict[str, Any]) -> list[str]:
    """Derive canonical boolean factor tags from a stored candidate payload."""
    tags: list[str] = []
    sec = cand.get("sec") or {}
    ins = sec.get("insider_summary") or {}
    if (ins.get("open_market_buys") or 0) > 0:
        tags.append("insider_buy")

    earn = cand.get("earnings") or {}
    if earn.get("is_pead"):
        tags.append("pead")
    if (earn.get("beat_streak") or 0) >= 3:
        tags.append("beat_streak_3plus")
    if str(earn.get("eps_revision_direction") or "").upper() == "UP":
        tags.append("eps_rev_up")

    ats = cand.get("ats_footprint") or {}
    if ats.get("ats_accumulation_spike"):
        tags.append("ats_spike")

    opt = cand.get("options_flow") or {}
    if opt.get("gex"):
        tags.append("gex_present")

    lp = cand.get("lazy_prices") or {}
    if lp.get("available") and str(lp.get("signal") or "").upper() in {"HIGH_CHANGE", "MAJOR_CHANGE", "BEARISH_SHIFT"}:
        tags.append("lazy_prices_alert")

    stakes = cand.get("activist_stakes") or sec.get("activist_stakes") or {}
    if stakes.get("has_fresh_activist_13d"):
        tags.append("activist_13d")

    return tags


def _load_candidate_context(data_dir: Path, run_dates: set[str]) -> tuple[dict[str, str], dict[tuple[str, str], list[str]]]:
    """Load `{run_date: 'CALM'|'CHOPPY'}` and `{(run_date, TICKER): [tags]}` from local candidate files."""
    regime_by_date: dict[str, str] = {}
    tags_by_key: dict[tuple[str, str], list[str]] = {}
    for d in sorted(run_dates):
        if len(d) != 10:
            continue
        p = data_dir / f"candidates_{d}.json"
        if not p.is_file():
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        macro = payload.get("macro") or {}
        if "choppy_regime" in macro:
            regime_by_date[d] = "CHOPPY" if macro.get("choppy_regime") else "CALM"
        for items in (payload.get("buckets") or {}).values():
            if not isinstance(items, list):
                continue
            for cand in items:
                sym = str(cand.get("ticker") or "").upper().strip()
                if sym:
                    tags_by_key[(d, sym)] = _extract_candidate_tags(cand)
    return regime_by_date, tags_by_key


def _summarize_cohort(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute win rate, mean/median excess return, profit factor, and expectancy for a cohort."""
    n = len(rows)
    if n == 0:
        return {
            "count": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "mean_excess_pct": None,
            "median_excess_pct": None,
            "profit_factor": None,
            "expectancy_pct": None,
            "avg_market_rel_pct": None,
        }
    rets = [float(r["excess_after_cost"]) * 100.0 for r in rows]
    wins = [x for x in rets if x > 0]
    losses = [x for x in rets if x <= 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        pf: float | None = round(gross_profit / gross_loss, 2)
    elif gross_profit > 0:
        pf = 99.99
    else:
        pf = 0.0

    rel_vals = [float(r["market_rel_after_cost"]) * 100.0 for r in rows if r.get("market_rel_after_cost") is not None]
    mean_ret = round(sum(rets) / n, 2)
    return {
        "count": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "mean_excess_pct": mean_ret,
        "median_excess_pct": round(float(median(rets)), 2),
        "profit_factor": pf,
        "expectancy_pct": mean_ret,
        "avg_market_rel_pct": round(sum(rel_vals) / len(rel_vals), 2) if rel_vals else None,
    }


def build_factor_attribution(
    ledger_db_path: Path = LEDGER_DB_PATH,
    data_dir: Path = DATA_DIR,
    *,
    min_samples: int = 3,
    use_shadow: bool = False,
) -> dict[str, Any]:
    """Run local read-only factor attribution across all closed graded picks in `signal_ledger.db`."""
    sig_table = "shadow_signals" if use_shadow else "signals"
    grade_table = "shadow_grades" if use_shadow else "signal_grades"
    db_path = Path(ledger_db_path)
    if not db_path.is_file():
        return {
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source_table": sig_table,
            "total_closed": 0,
            "overall": _summarize_cohort([]),
            "by_bucket": {},
            "by_direction": {},
            "by_regime": {},
            "by_signal_tag": {},
            "recommendations": ["No signal ledger database found yet."],
        }

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows_raw = conn.execute(
            f"""
            SELECT s.run_date, s.ticker, s.bucket, s.direction,
                   g.verdict, g.excess_after_cost, g.market_rel_after_cost
            FROM {sig_table} s
            JOIN {grade_table} g ON g.signal_id = s.id
            WHERE g.excess_after_cost IS NOT NULL
            ORDER BY s.run_date ASC, s.id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    closed: list[dict[str, Any]] = []
    run_dates: set[str] = set()
    for r in rows_raw:
        verdict = str(r[4] or "").upper().strip()
        if verdict in EXCLUDED_VERDICTS:
            continue
        rd = str(r[0])[:10]
        run_dates.add(rd)
        closed.append(
            {
                "run_date": rd,
                "ticker": str(r[1]).upper().strip(),
                "bucket": int(r[2]),
                "direction": str(r[3]).upper().strip(),
                "verdict": verdict,
                "excess_after_cost": float(r[5]),
                "market_rel_after_cost": float(r[6]) if r[6] is not None else None,
            }
        )

    regime_by_date, tags_by_key = _load_candidate_context(Path(data_dir), run_dates)

    by_bucket: dict[str, list[dict[str, Any]]] = {}
    by_direction: dict[str, list[dict[str, Any]]] = {}
    by_regime: dict[str, list[dict[str, Any]]] = {}
    by_tag: dict[str, list[dict[str, Any]]] = {}

    for rec in closed:
        b_label = BUCKET_LABELS.get(rec["bucket"], f"Bucket {rec['bucket']}")
        by_bucket.setdefault(b_label, []).append(rec)
        by_direction.setdefault(rec["direction"], []).append(rec)
        reg = regime_by_date.get(rec["run_date"], "UNKNOWN")
        by_regime.setdefault(reg, []).append(rec)
        for tag in tags_by_key.get((rec["run_date"], rec["ticker"]), []):
            by_tag.setdefault(tag, []).append(rec)

    bucket_stats = {k: _summarize_cohort(v) for k, v in sorted(by_bucket.items())}
    dir_stats = {k: _summarize_cohort(v) for k, v in sorted(by_direction.items())}
    reg_stats = {k: _summarize_cohort(v) for k, v in sorted(by_regime.items())}
    tag_stats = {k: _summarize_cohort(v) for k, v in sorted(by_tag.items())}

    recommendations: list[str] = []
    eligible_groups: list[tuple[str, dict[str, Any]]] = []
    for prefix, mapping in (
        ("Bucket", bucket_stats),
        ("Direction", dir_stats),
        ("Regime", reg_stats),
        ("Tag", tag_stats),
    ):
        for name, st in mapping.items():
            if st["count"] >= min_samples and st["expectancy_pct"] is not None:
                label = name if name.startswith(prefix) else f"{prefix} {name}"
                eligible_groups.append((label, st))

    if not closed:
        recommendations.append("No closed graded picks yet; attribution activates automatically once picks close.")
    elif not eligible_groups:
        recommendations.append(
            f"Only {len(closed)} closed picks recorded (below min_samples={min_samples}); keep accumulating live grades."
        )
    else:
        eligible_groups.sort(key=lambda item: float(item[1]["expectancy_pct"]), reverse=True)
        best_name, best_st = eligible_groups[0]
        recommendations.append(
            f"Strongest cohort: {best_name} ({best_st['win_rate_pct']}% win rate, "
            f"{best_st['expectancy_pct']:+.2f}% mean excess over {best_st['count']} picks)."
        )
        worst_name, worst_st = eligible_groups[-1]
        if worst_name != best_name and float(worst_st["expectancy_pct"]) < 0:
            recommendations.append(
                f"Weakest cohort: {worst_name} ({worst_st['win_rate_pct']}% win rate, "
                f"{worst_st['expectancy_pct']:+.2f}% mean excess over {worst_st['count']} picks) — tighten filters."
            )

    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source_table": sig_table,
        "total_closed": len(closed),
        "min_samples": int(min_samples),
        "overall": _summarize_cohort(closed),
        "by_bucket": bucket_stats,
        "by_direction": dir_stats,
        "by_regime": reg_stats,
        "by_signal_tag": tag_stats,
        "recommendations": recommendations,
    }


def format_attribution_markdown(report: dict[str, Any]) -> str:
    """Render factor attribution dictionary as a concise Markdown scorecard."""
    lines = [
        "# Equity Pulse Factor Attribution Scorecard",
        f"- Source table: `{report.get('source_table', 'signals')}`",
        f"- Closed graded picks: `{report.get('total_closed', 0)}`",
        "",
    ]
    overall = report.get("overall") or {}
    if overall.get("count", 0) > 0:
        lines.append(
            f"**Overall:** Win rate `{overall['win_rate_pct']}%` | "
            f"Mean excess `{overall['mean_excess_pct']:+.2f}%` | "
            f"Median `{overall['median_excess_pct']:+.2f}%` | "
            f"Profit factor `{overall['profit_factor']}`"
        )
        lines.append("")

    def _add_table(title: str, mapping: dict[str, dict[str, Any]]) -> None:
        if not mapping:
            return
        lines.append(f"## {title}")
        lines.append("| Cohort | Picks | Win Rate | Mean Excess | Median | Profit Factor |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")
        for label, st in mapping.items():
            wr = f"{st['win_rate_pct']:.1f}%" if st.get("win_rate_pct") is not None else "n/a"
            me = f"{st['mean_excess_pct']:+.2f}%" if st.get("mean_excess_pct") is not None else "n/a"
            md = f"{st['median_excess_pct']:+.2f}%" if st.get("median_excess_pct") is not None else "n/a"
            pf = f"{st['profit_factor']:.2f}" if st.get("profit_factor") is not None else "n/a"
            lines.append(f"| {label} | {st['count']} | {wr} | {me} | {md} | {pf} |")
        lines.append("")

    _add_table("By Bucket", report.get("by_bucket") or {})
    _add_table("By Direction", report.get("by_direction") or {})
    _add_table("By Market Regime", report.get("by_regime") or {})
    _add_table("By Signal Tag", report.get("by_signal_tag") or {})

    recs = report.get("recommendations") or []
    if recs:
        lines.append("## Key Findings")
        for r in recs:
            lines.append(f"- {r}")
    return "\n".join(lines) + "\n"
