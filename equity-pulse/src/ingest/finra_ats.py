"""FINRA OTC Transparency (Weekly ATS / Dark Pool) institutional footprint parser and fetcher.

Uses FINRA's free public OTC Market weekly summary endpoint (`ATS_W_SMBL`) to measure weekly
off-exchange (dark pool) share volume, average block size (shares/trade), and 4-week volume
spikes per ticker. Gracefully returns empty results when offline or unavailable.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from src.config import get_sec_user_agent

FINRA_ATS_WEEKLY_URL = "https://api.finra.org/data/group/otcMarket/name/weeklySummary"


@dataclass
class FinraAtsRecord:
    week_start: str
    symbol: str
    total_shares: int
    total_trades: int
    tier: str = ""
    last_reported_date: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_finra_ats_rows(rows: list[dict[str, Any]]) -> dict[str, list[FinraAtsRecord]]:
    """Parse FINRA weeklySummary JSON rows into symbol -> list[FinraAtsRecord] (aggregated per week)."""
    by_sym_week: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("issueSymbolIdentifier") or row.get("symbol") or "").strip().upper()
        week = str(row.get("weekStartDate") or row.get("week_start") or "")[:10]
        if not sym or not week:
            continue
        try:
            shares = int(round(float(row.get("totalWeeklyShareQuantity") or row.get("total_shares") or 0)))
            trades = int(round(float(row.get("totalWeeklyTradeCount") or row.get("total_trades") or 0)))
        except (TypeError, ValueError):
            continue
        if shares <= 0:
            continue
        key = (sym, week)
        cur = by_sym_week.get(key)
        if cur is None:
            by_sym_week[key] = {
                "week_start": week,
                "symbol": sym,
                "total_shares": shares,
                "total_trades": max(trades, 0),
                "tier": str(row.get("tierIdentifier") or ""),
                "last_reported_date": str(row.get("lastReportedDate") or "")[:10],
            }
        else:
            cur["total_shares"] += shares
            cur["total_trades"] += max(trades, 0)

    by_symbol: dict[str, list[FinraAtsRecord]] = {}
    for item in by_sym_week.values():
        by_symbol.setdefault(item["symbol"], []).append(FinraAtsRecord(**item))
    for recs in by_symbol.values():
        recs.sort(key=lambda r: r.week_start, reverse=True)
    return by_symbol


def summarize_ats_footprint(
    records: list[FinraAtsRecord] | None,
    avg_daily_vol_20d: float | None = None,
) -> dict[str, Any]:
    """Compute latest weekly ATS volume, block size (shares/trade), 4w spike ratio, and dark-pool share."""
    if not records:
        return {
            "available": False,
            "ats_accumulation_spike": False,
            "summary": "no FINRA ATS dark-pool summary available",
        }
    ordered = sorted(records, key=lambda r: r.week_start, reverse=True)
    latest = ordered[0]
    prior = ordered[1:5]
    avg_4w = (sum(r.total_shares for r in prior) / len(prior)) if prior else None
    vol_ratio_4w = (latest.total_shares / avg_4w) if (avg_4w and avg_4w > 0) else None
    avg_trade_size = (latest.total_shares / latest.total_trades) if latest.total_trades > 0 else None
    est_weekly_vol = (float(avg_daily_vol_20d) * 5.0) if (avg_daily_vol_20d and avg_daily_vol_20d > 0) else None
    ats_share = (latest.total_shares / est_weekly_vol) if est_weekly_vol else None

    spike_by_ratio = bool(
        vol_ratio_4w is not None and vol_ratio_4w >= 1.50 and latest.total_shares >= 250_000
    )
    spike_by_blocks = bool(
        ats_share is not None
        and ats_share >= 0.20
        and avg_trade_size is not None
        and avg_trade_size >= 300.0
        and latest.total_shares >= 250_000
    )
    ats_spike = spike_by_ratio or spike_by_blocks

    parts = [f"week {latest.week_start}: {latest.total_shares:,} ATS shares"]
    if vol_ratio_4w is not None:
        parts.append(f"{vol_ratio_4w:.2f}x 4w avg")
    if ats_share is not None:
        parts.append(f"{ats_share * 100:.1f}% of est weekly vol")
    if avg_trade_size is not None:
        parts.append(f"{avg_trade_size:.0f} sh/trade")

    return {
        "available": True,
        "latest_week_start": latest.week_start,
        "latest_ats_shares": latest.total_shares,
        "latest_ats_trades": latest.total_trades,
        "avg_shares_per_trade": round(avg_trade_size, 1) if avg_trade_size is not None else None,
        "ats_4w_avg_shares": int(round(avg_4w)) if avg_4w is not None else None,
        "ats_vol_ratio_4w": round(vol_ratio_4w, 2) if vol_ratio_4w is not None else None,
        "ats_share_of_weekly_vol": round(ats_share, 4) if ats_share is not None else None,
        "ats_accumulation_spike": ats_spike,
        "summary": "; ".join(parts),
    }


def _candidate_week_mondays(as_of: dt.date, count: int = 8) -> list[str]:
    """Recent Mondays going back from `as_of - 14d` (FINRA publishes ATS Tier 1 with a 2-week lag)."""
    start = as_of - dt.timedelta(days=14)
    monday = start - dt.timedelta(days=start.weekday())
    return [(monday - dt.timedelta(days=7 * i)).isoformat() for i in range(count)]


def fetch_recent_finra_ats(
    as_of: dt.date,
    weeks: int = 5,
    timeout: float = 12.0,
    report: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, list[FinraAtsRecord]]:
    """Fetch up to `weeks` recent FINRA ATS weekly summaries (T1 & T2) with optional disk cache."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": get_sec_user_agent(warn=False),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
    )

    merged: dict[str, list[FinraAtsRecord]] = {}
    loaded_weeks: list[str] = []
    from_disk: list[str] = []
    errors: list[str] = []

    for week_str in _candidate_week_mondays(as_of, count=max(weeks + 3, 6)):
        if len(loaded_weeks) >= weeks:
            break
        saved = Path(cache_dir) / f"ats_{week_str}.json" if cache_dir else None
        rows: list[dict[str, Any]] | None = None
        if saved is not None and saved.exists():
            try:
                rows = json.loads(saved.read_text(encoding="utf-8"))
                if isinstance(rows, list) and rows:
                    from_disk.append(week_str)
                else:
                    rows = None
            except (OSError, ValueError):
                rows = None

        if rows is None:
            payload = {
                "fields": [
                    "issueSymbolIdentifier",
                    "weekStartDate",
                    "totalWeeklyShareQuantity",
                    "totalWeeklyTradeCount",
                    "tierIdentifier",
                    "lastReportedDate",
                ],
                "compareFilters": [
                    {"compareType": "EQUAL", "fieldName": "summaryTypeCode", "fieldValue": "ATS_W_SMBL"},
                    {"compareType": "EQUAL", "fieldName": "weekStartDate", "fieldValue": week_str},
                ],
                "limit": 5000,
            }
            try:
                resp = session.post(FINRA_ATS_WEEKLY_URL, json=payload, timeout=timeout)
                if resp.status_code in (204, 404):
                    continue
                if resp.status_code != 200:
                    errors.append(f"{week_str}: HTTP {resp.status_code}")
                    continue
                parsed_json = resp.json()
                if not isinstance(parsed_json, list) or not parsed_json:
                    continue
                rows = parsed_json
                if saved is not None:
                    try:
                        saved.parent.mkdir(parents=True, exist_ok=True)
                        tmp = saved.with_suffix(".json.tmp")
                        tmp.write_text(json.dumps(rows), encoding="utf-8")
                        tmp.replace(saved)
                    except OSError:
                        pass
            except Exception as exc:
                errors.append(f"{week_str}: {type(exc).__name__}")
                # Fail fast on network/DNS errors rather than retrying 8 weeks
                break

        parsed_week = parse_finra_ats_rows(rows)
        if parsed_week:
            for sym, recs in parsed_week.items():
                merged.setdefault(sym, []).extend(recs)
            loaded_weeks.append(week_str)

    for recs in merged.values():
        recs.sort(key=lambda r: r.week_start, reverse=True)

    if report is not None:
        report.update(
            {
                "finra_ats_weeks_loaded": loaded_weeks,
                "finra_ats_from_disk": from_disk,
                "finra_ats_symbols": len(merged),
                "finra_ats_errors": errors[:3],
            }
        )
    if errors and not loaded_weeks:
        print(f"warning: FINRA ATS dark-pool feed unavailable ({'; '.join(errors[:2])})", file=sys.stderr)
    return merged
