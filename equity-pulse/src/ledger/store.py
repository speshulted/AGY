"""SQLite Signal Ledger: cooldowns, honest grading against a benchmark after costs, scorecards.

Grading rules (spec step 5): entry at the first trading day after run_date, filled at that day's OPEN;
gap-aware stop / target exits; cost per side tiered by the stock's dollar volume; total-return (dividend-
adjusted) moves on both the pick and the benchmark; every pick judged against buy-and-hold of the
benchmark (IWM), and shorts also on whether they fell more than IWM. A closed signal is never re-graded.
No pick leaves the grade silently: NO_ENTRY, data_gap and VOID (price history re-stated with no split
to explain it) cover a delisted, halted or re-stated ticker. Splits are read from the bar feed and the
pick's levels are rescaled, so a split can never fake a stop-out.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Callable

from src.config import LEDGER_DB_PATH, UniverseConfig, load_universe_config

SIGNALS_TABLE = "signals"
GRADES_TABLE = "signal_grades"
SHADOW_SIGNALS_TABLE = "shadow_signals"
SHADOW_GRADES_TABLE = "shadow_grades"

# Bar contract (fetcher -> grader): {"date": "YYYY-MM-DD", "open": f, "high": f, "low": f, "close": f}, plus optional
# "adj_close" (dividend-adjusted close; total return = close moves times the adj_close/close factor), "volume" and
# "split" (shares after per share before, on the split's ex-date; OHLC from the feed is already split-adjusted).
BarFetcher = Callable[[str, str], list[dict[str, Any]]]

# Second benchmark for Ted's 20-day alpha vs SPY (his store.py computes alpha vs SPY and IWM).
SPY = "SPY"
# Bars fetched from this many calendar days before a pick's ref date, so dollar volume can be read for picks
# recorded before the ledger stored it.
LOOKBACK_DAYS = 45
VOID = "VOID"  # terminal verdict: price history re-stated with no split to explain it, still so past the horizon


def cost_per_side_for(dollar_volume: float | None, cfg: UniverseConfig) -> float:
    """Cost per side from the tier table (universe.yaml grading.cost_tiers); unknown volume pays the costliest."""
    if dollar_volume is None or dollar_volume <= 0:
        return cfg.grading_cost_per_side
    for min_dv, cost in sorted(cfg.grading_cost_tiers, reverse=True):
        if dollar_volume >= min_dv:
            return float(cost)
    return cfg.grading_cost_per_side


def _split_scale(bars: list[dict[str, Any]], after: str) -> float:
    """Product of split ratios on ex-dates after `after`: the stored levels (pre-split dollars) divide by it."""
    scale = 1.0
    for b in bars:
        r = b.get("split")
        if r and float(r) > 0 and str(b["date"]) > after:
            scale *= float(r)
    return scale


def _adj(bar: dict[str, Any]) -> float:
    """Dividend factor of one bar (adj_close / close); 1.0 when the feed gives no adjusted close."""
    adj, close = bar.get("adj_close"), bar.get("close")
    if adj is None or not close:
        return 1.0
    return float(adj) / float(close)


def _dollar_volume(sig: dict[str, Any], bars: list[dict[str, Any]]) -> float | None:
    """The screen's 20-day average dollar volume, else the mean close x volume of the 20 bars up to the ref date."""
    stored = sig.get("avg_dollar_volume")
    if stored is not None and float(stored) > 0:
        return float(stored)
    upto = str(sig.get("ref_date") or sig["run_date"])
    vals = [float(b["close"]) * float(b["volume"]) for b in bars if b["date"] <= upto and b.get("volume")]
    vals = vals[-20:]
    return sum(vals) / len(vals) if vals else None


def horizon_for(sig: dict[str, Any], cfg: UniverseConfig) -> int:
    """The horizon stored with the pick when it was recorded; the config's for its bucket otherwise."""
    h = sig.get("horizon_days")
    return int(h) if h else cfg.grading_horizon_days.get(int(sig["bucket"]), 20)


def signed_return(direction: str, p0: float, pt: float) -> float:
    """Direction-adjusted return: d * (Pt - P0) / P0 (+1 LONG, -1 SHORT)."""
    if p0 <= 0:
        raise ValueError("Reference price p0 must be positive.")
    d = 1.0 if direction.upper() == "LONG" else -1.0
    return d * ((pt - p0) / p0)


def _trading_days_between(start: dt.date, end: dt.date) -> int:
    if end <= start:
        return 0
    days = 0
    cur = start + dt.timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += dt.timedelta(days=1)
    return days


def _open_of(bar: dict[str, Any]) -> float:
    """Bar open; older fetchers without an open fall back to the close."""
    val = bar.get("open")
    return float(val if val is not None else bar["close"])


def evaluate_signal(
    sig: dict[str, Any],
    bars: list[dict[str, Any]],
    bench_bars: list[dict[str, Any]],
    cfg: UniverseConfig,
) -> dict[str, Any]:
    """Pure grading of one signal. Returns the grade fields; `verdict` is PENDING until it closes."""
    direction = str(sig["direction"]).upper()
    run_date = str(sig["run_date"])
    ref_date = sig.get("ref_date")
    # Splits after the ref date: the feed's prices are in post-split dollars, the stored levels in pre-split ones.
    scale = _split_scale(bars, str(ref_date or run_date))
    ref_price = float(sig["ref_price"]) / scale
    stop = float(sig["stop_price"]) / scale
    target = float(sig["target_price"]) / scale
    zone_lo = float(sig["entry_low"]) / scale if sig.get("entry_low") is not None else None
    zone_hi = float(sig["entry_high"]) / scale if sig.get("entry_high") is not None else None
    cost = cost_per_side_for(_dollar_volume(sig, bars), cfg)
    horizon = horizon_for(sig, cfg)
    out: dict[str, Any] = {
        "verdict": "PENDING",
        "grade_flag": None,
        "entry_date": None,
        "entry_fill": None,
        "exit_date": None,
        "exit_fill": None,
        "excess_after_cost": None,
        "exit_reason": None,
        "entry_in_zone": None,
        "bench_ret": None,
        "market_rel_after_cost": None,
        "cost_per_side": cost,
        "split_factor": scale,
        "price_basis": "total_return" if any(b.get("adj_close") is not None for b in bars) else "price",
    }
    bench_after = [b for b in bench_bars if b["date"] > run_date]

    # History re-stated: the ref_date close re-read today (split-adjusted) vs the stored ref_price.
    if ref_date:
        ref_bar = next((b for b in bars if b["date"] == ref_date), None)
        if ref_bar is not None and ref_price > 0:
            if abs(float(ref_bar["close"]) / ref_price - 1.0) > cfg.grading_restate_max:
                out["grade_flag"] = "price_anomaly"
                # Retried each pass (a feed glitch heals itself); still re-stated once the benchmark is past the
                # pick's horizon plus no_bar_days sessions, the pick closes as VOID and leaves every mean.
                last = horizon + cfg.grading_no_bar_days
                if len(bench_after) >= last:
                    out["verdict"] = VOID
                    out["exit_date"] = bench_after[last - 1]["date"]
                return out

    entry_bars = [b for b in bars if b["date"] > run_date]

    # Never priced: no ticker bar by the no_bar_days-th IWM session after run_date. Judged on dates, not on whether
    # bars exist now, so a stock that resumes later gets the same NO_ENTRY whichever day grading runs.
    cutoff = bench_after[cfg.grading_no_bar_days - 1]["date"] if len(bench_after) >= cfg.grading_no_bar_days else None
    if not entry_bars or (cutoff is not None and entry_bars[0]["date"] > cutoff):
        if cutoff is not None:
            out["verdict"] = "NO_ENTRY"
            out["exit_date"] = cutoff
        return out

    entry_bar = entry_bars[0]
    entry = _open_of(entry_bar)
    out["entry_date"] = entry_bar["date"]
    out["entry_fill"] = entry
    if zone_lo is not None and zone_hi is not None:
        lo_z, hi_z = min(zone_lo, zone_hi), max(zone_lo, zone_hi)
        out["entry_in_zone"] = 1 if lo_z - 1e-9 <= entry <= hi_z + 1e-9 else 0

    exit_fill: float | None = None
    exit_date: str | None = None
    reason: str | None = None

    for b in entry_bars[:horizon]:
        op, hi, lo = _open_of(b), float(b["high"]), float(b["low"])
        if direction == "LONG":
            if lo <= stop:
                exit_fill, reason = min(op, stop), "stop"
            elif hi >= target:
                exit_fill, reason = max(op, target), "target"
        else:
            if hi >= stop:
                exit_fill, reason = max(op, stop), "stop"
            elif lo <= target:
                exit_fill, reason = min(op, target), "target"
        if reason:
            exit_date = b["date"]
            break

    if reason is None and len(entry_bars) >= horizon:
        last = entry_bars[horizon - 1]
        exit_fill, exit_date, reason = float(last["close"]), last["date"], "horizon"

    if reason is None:
        last_bar = entry_bars[-1]
        newer_bench = [b for b in bench_bars if b["date"] > last_bar["date"]]
        if len(newer_bench) >= cfg.grading_no_bar_days:
            exit_fill, exit_date, reason = float(last_bar["close"]), last_bar["date"], "data_gap"
            out["grade_flag"] = "data_gap"

    if reason is None or exit_fill is None or exit_date is None:
        return out

    bench_by_date = {b["date"]: b for b in bench_bars}
    b_in = bench_by_date.get(out["entry_date"])
    b_out = bench_by_date.get(exit_date)
    if b_in is None or b_out is None:
        out["grade_flag"] = None
        return out  # benchmark bar missing: stay PENDING and retry next pass
    # Total return: dividends paid between entry and exit enter through the adj_close/close factor on both sides.
    bench_ret = (float(b_out["close"]) * _adj(b_out)) / (_open_of(b_in) * _adj(b_in)) - 1.0
    exit_bar = next(b for b in entry_bars if b["date"] == exit_date)
    stock_ret = (exit_fill * _adj(exit_bar)) / (entry * _adj(entry_bar)) - 1.0

    raw = stock_ret if direction == "LONG" else -stock_ret
    excess = round(raw - 2.0 * cost - bench_ret, 10)
    # Market-relative: a long is the same as excess; a short counts as right when it fell more than IWM after costs.
    market_rel = excess if direction == "LONG" else round(raw - 2.0 * cost + bench_ret, 10)

    out["exit_date"] = exit_date
    out["exit_fill"] = exit_fill
    out["exit_reason"] = reason
    out["excess_after_cost"] = excess
    out["bench_ret"] = round(bench_ret, 10)
    out["market_rel_after_cost"] = market_rel
    out["verdict"] = "BEAT" if excess > 0 else "LAGGED"
    return out


def judge_reading(
    excesses: list[float],
    entry_dates: set[str],
    min_closed: int,
    min_entry_dates: int,
    words: tuple[str, str, str] = ("ahead of IWM so far", "behind IWM so far", "no clear difference from IWM"),
) -> dict[str, Any]:
    """Apply the judging rule fixed in config: too few to judge (no information), else mean with a 95% range.

    `words` are the ahead / behind / unclear readings; shorts judged against the market pass their own."""
    n = len(excesses)
    d = len(entry_dates)
    mean = sum(excesses) / n if n else None
    if n < min_closed or d < min_entry_dates:
        return {
            "n": n,
            "days": d,
            "mean": mean,
            "range": None,
            "no_information": True,
            "reading": (
                f"too few to judge yet ({n} of {min_closed} picks, {d} of {min_entry_dates} days): "
                "no information either way, not a warning sign"
            ),
            "range_line": "range: not yet",
        }
    var = sum((x - mean) ** 2 for x in excesses) / (n - 1)
    half = 1.96 * math.sqrt(var) / math.sqrt(n)
    lo, hi = mean - half, mean + half
    if lo > 0:
        reading = words[0]
    elif hi < 0:
        reading = words[1]
    else:
        reading = words[2]
    return {
        "n": n,
        "days": d,
        "mean": mean,
        "range": (lo, hi),
        "no_information": False,
        "reading": reading,
        "range_line": (
            f"range {lo * 100:+.2f}% to {hi * 100:+.2f}%. A reading, not proof: picks from the same week move together."
        ),
    }


SHORT_MARKET_WORDS = ("fell more than IWM so far", "fell less than IWM so far", "no clear difference from IWM")


def _judged(r: Any) -> float | None:
    """The figure a pick is judged on: a long's excess over holding IWM; a short's fall beyond IWM's (both after
    costs). The IWM-only figure for a short stays on the page as its opportunity cost."""
    if str(r["direction"]).upper() == "SHORT":
        v = r["market_rel_after_cost"]
    else:
        v = r["excess_after_cost"]
    return float(v) if v is not None else None


def _row_triggers(r: Any) -> list[str]:
    raw = r["triggers_json"]
    if raw:
        try:
            tags = [str(t) for t in json.loads(raw)]
            if tags:
                return tags
        except (TypeError, ValueError):
            pass
    return [r["trigger_type"] or "not recorded"]


def _critic_line(bucket: int, long_reading: dict[str, Any], short_reading: dict[str, Any],
                 scope: str = "all closed picks") -> str:
    """The one line per bucket the critic is given: longs vs holding IWM, shorts vs the market, after costs."""
    return (
        f"Bucket {bucket} ({scope}). Longs, judged against holding IWM after costs: {long_reading['reading']}. "
        f"Shorts, judged on whether they fell more than IWM after costs: {short_reading['reading']}."
    )


def _suspect_prices(r: Any) -> bool:
    """A grade row whose price history was re-stated with no split to explain it (VOID, or price_anomaly while it
    is retried): its raw returns come from that history, so it is left out of every mean."""
    return r["verdict"] == VOID or r["grade_flag"] == "price_anomaly"


def _short_market_verdict(r: Any) -> dict[str, Any]:
    """For a short: `verdict_vs_market` (FELL_MORE / FELL_LESS / PENDING) and `vs_market_pct`; nothing for a long."""
    if r["direction"] != "SHORT":
        return {}
    v = r["market_rel_after_cost"]
    if v is None:
        return {"verdict_vs_market": "PENDING", "vs_market_pct": None}
    return {"verdict_vs_market": "FELL_MORE" if float(v) > 0 else "FELL_LESS",
            "vs_market_pct": round(float(v) * 100.0, 2)}


_CLOSE_WORDS = {"HIT_TARGET": "hit its target", "STOPPED_OUT": "stopped out", "TIME_EXPIRED": "ran out of time"}


def _how_closed(r: Any) -> str:
    """How a closed grade ended, in plain words; a terminal row that is not a trade says why it was not graded."""
    if r["verdict"] == "NO_ENTRY":
        return "never traded after the pick, so it was not graded"
    if r["verdict"] == VOID:
        return "was voided (its price history was re-stated), so it was not graded"
    if r["grade_flag"] == "data_gap":
        return "stopped trading and was closed at its last price"
    return _CLOSE_WORDS.get(r["outcome_status"] or "", "closed")


def _closed_phrase(c: dict[str, Any]) -> str:
    """One closed pick in plain words: 'MMSI (long, picked 2026-12-08) stopped out, lagged IWM by 3.34% after costs'.
    The beat / lagged word comes from the stored verdict, never the rounded figure."""
    head = f"{c['ticker']} ({c['direction'].lower()}, picked {c['picked_on']}) {c['how_closed']}"
    if not c.get("gradable"):
        return head
    if c["direction"] == "SHORT":
        v, word = c.get("vs_market_pct"), c.get("verdict_vs_market")
        if v is None or word not in ("FELL_MORE", "FELL_LESS"):
            return head
        return f"{head}, fell {'more' if word == 'FELL_MORE' else 'less'} than the market (by {abs(v):.2f}% after costs)"
    x = c.get("excess_pct")
    return f"{head}, {'beat' if c['verdict'] == 'BEAT' else 'lagged'} IWM (by {abs(x):.2f}% after costs)"


def _ted_direction_stats(long_rets: list[float], short_rets: list[float]) -> dict[str, Any]:
    """Ted's previous-day stats (his store.py get_previous_day_accuracy): signed next-day returns from the ref
    price, hit rate, average, profit factor (gains / losses; gains x 100 when nothing lost), per side."""
    rets = long_rets + short_rets
    hits = sum(1 for x in rets if x > 0)
    gains = sum(x for x in rets if x > 0)
    losses = abs(sum(x for x in rets if x < 0))
    if not rets:
        pf = None
    elif losses == 0:
        pf = round(gains * 100.0, 2) if gains > 0 else 0.0
    else:
        pf = round(gains / losses, 2)

    def _side(xs: list[float]) -> dict[str, Any]:
        h = sum(1 for x in xs if x > 0)
        return {"count": len(xs), "hits": h, "hit_rate_pct": round(h / len(xs) * 100.0, 1) if xs else None}

    return {
        "evaluated_direction_count": len(rets),
        "hits": hits,
        "hit_rate_pct": round(hits / len(rets) * 100.0, 1) if rets else None,
        "profit_factor": pf,
        "avg_signed_return_pct": round(sum(rets) / len(rets) * 100.0, 2) if rets else None,
        "long_accuracy": _side(long_rets),
        "short_accuracy": _side(short_rets),
    }


def _ddl(sig_t: str, grade_t: str) -> str:
    return f"""
    CREATE TABLE IF NOT EXISTS {sig_t} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_date TEXT NOT NULL,
        ticker TEXT NOT NULL,
        direction TEXT NOT NULL CHECK(direction IN ('LONG', 'SHORT')),
        bucket INTEGER NOT NULL CHECK(bucket IN (1, 2, 3, 4)),
        market_cap REAL,
        ref_price REAL NOT NULL,
        entry_low REAL NOT NULL,
        entry_high REAL NOT NULL,
        stop_price REAL NOT NULL,
        target_price REAL NOT NULL,
        reward_risk_ratio REAL NOT NULL,
        conviction INTEGER CHECK(conviction IS NULL OR conviction BETWEEN 1 AND 5),
        catalyst_summary TEXT DEFAULT '',
        sec_urls_json TEXT DEFAULT '[]',
        critic_warnings TEXT DEFAULT '',
        ref_date TEXT,
        setup_hash TEXT,
        model_id TEXT,
        conviction_reason TEXT,
        screen_score REAL,
        trigger_type TEXT,
        triggers_json TEXT,
        strategy_style TEXT,
        sector TEXT,
        industry TEXT,
        regime TEXT,
        avg_dollar_volume REAL,
        horizon_days INTEGER,
        critic_reviewed INTEGER
    );

    CREATE INDEX IF NOT EXISTS idx_{sig_t}_ticker_bucket_date ON {sig_t}(ticker, bucket, run_date);

    CREATE TABLE IF NOT EXISTS {grade_t} (
        signal_id INTEGER PRIMARY KEY REFERENCES {sig_t}(id) ON DELETE CASCADE,
        ret_1d REAL,
        ret_5d REAL,
        ret_20d REAL,
        ret_60d REAL,
        alpha_spy_20d REAL,
        alpha_iwm_20d REAL,
        max_favorable_excursion REAL,
        max_adverse_excursion REAL,
        latest_price REAL,
        latest_date TEXT,
        latest_ret REAL,
        outcome_status TEXT NOT NULL DEFAULT 'OPEN'
            CHECK(outcome_status IN ('OPEN', 'HIT_TARGET', 'STOPPED_OUT', 'TIME_EXPIRED')),
        graded_at TEXT NOT NULL,
        entry_date TEXT,
        entry_fill REAL,
        exit_date TEXT,
        exit_fill REAL,
        excess_after_cost REAL,
        grade_flag TEXT,
        verdict TEXT NOT NULL DEFAULT 'PENDING',
        entry_in_zone INTEGER,
        bench_ret REAL,
        market_rel_after_cost REAL,
        cost_per_side REAL,
        split_factor REAL,
        price_basis TEXT
    );
    """


# Columns added after the first schema: (column, type). Applied with ALTER when missing.
_SIGNAL_MIGRATIONS = [
    ("ref_date", "TEXT"),
    ("setup_hash", "TEXT"),
    ("model_id", "TEXT"),
    ("conviction_reason", "TEXT"),
    ("screen_score", "REAL"),
    ("trigger_type", "TEXT"),
    ("triggers_json", "TEXT"),
    ("strategy_style", "TEXT"),
    ("sector", "TEXT"),
    ("industry", "TEXT"),
    ("regime", "TEXT"),
    ("avg_dollar_volume", "REAL"),
    ("horizon_days", "INTEGER"),
    # 1 = the critic reviewed the card, 0 = published from the analyst's card when the critic gave no usable brief;
    # NULL on picks recorded before 2026-12-03 (all reviewed then).
    ("critic_reviewed", "INTEGER"),
]
# Horizons in force before horizon_days was stored (universe.yaml since step 5, commit bcdc64a): picks recorded
# then keep them.
_LEGACY_HORIZONS = {1: 5, 2: 20, 3: 60}
_GRADE_MIGRATIONS = [
    ("entry_in_zone", "INTEGER"),
    ("bench_ret", "REAL"),
    ("market_rel_after_cost", "REAL"),
    ("cost_per_side", "REAL"),
    ("split_factor", "REAL"),
    ("price_basis", "TEXT"),
    ("latest_price", "REAL"),
    ("latest_date", "TEXT"),
    ("latest_ret", "REAL"),
    ("entry_date", "TEXT"),
    ("entry_fill", "REAL"),
    ("exit_date", "TEXT"),
    ("exit_fill", "REAL"),
    ("excess_after_cost", "REAL"),
    ("grade_flag", "TEXT"),
    ("verdict", "TEXT NOT NULL DEFAULT 'PENDING'"),
]


# Trigger tags read from the screeners' own reason strings (src/screener/bucket_*.py), first match per tag.
# Order is priority: the first tag found is the pick's primary trigger_type.
_TRIGGER_PATTERNS: list[tuple[str, str]] = [
    ("insider_cluster", "Insider cluster"),
    ("insider_selling", "Officer distribution"),
    ("short_squeeze", "Short/FTD squeeze"),
    ("value", "Value Investing"),
    ("quality_growth", "Quality Growth Investing"),
    ("cash_runway", "Cash runway"),
    ("accruals", "Accrual divergence"),
    ("altman_distress", "Altman Z"),
    ("gap_8k", "on positive 8-K"),
    ("gap_8k", "on earnings 8-K"),
    ("negative_8k", "Negative 8-K"),
    ("negative_8k", "Earnings 8-K with gap down"),
    ("failed_earnings", "Failed earnings reaction"),
    ("etf_defensive", "Defensive Rotation"),
    ("etf_leveraged", "Tactical leveraged/inverse ETF"),
    ("etf_rotation", "ETF Rotation"),
    ("etf_breakdown", "ETF Breakdown"),
    ("breakout_55d", "55d breakout"),
    ("breakout_20d", "20d breakout"),
    ("breakdown", "Breakdown below"),
    ("options_flow", "options flow"),
    ("options_flow", "call flow"),
    ("options_flow", "put flow"),
]


def derive_triggers(candidate: dict[str, Any]) -> list[str]:
    """Trigger tags for one screen candidate. A screener's own `trigger_type` comes first when it gives one."""
    tags: list[str] = []
    own = candidate.get("trigger_type")
    if own:
        tags.append(str(own))
    text = " | ".join(str(r) for r in candidate.get("reasons") or []).lower()
    for tag, needle in _TRIGGER_PATTERNS:
        if needle.lower() in text and tag not in tags:
            tags.append(tag)
    if not tags or tags == ["options_flow"]:
        # Bucket 1 picks with only the volume-and-trend reasons, or a pick whose only trigger is options flow
        base = {(1, "LONG"): "volume_trend", (1, "SHORT"): "breakdown", (2, "LONG"): "swing_long",
                (2, "SHORT"): "lower_high"}.get((int(candidate.get("bucket", 0)), str(candidate.get("direction", "")).upper()))
        if base and base not in tags:
            tags.insert(0, base)
    return tags or ["unclassified"]


def signal_context(candidate: dict[str, Any], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Why a pick was made, from the screen's own output: stored with every signal and shadow signal."""
    metrics = candidate.get("metrics") or {}
    macro = (payload or {}).get("macro") or {}
    tags = derive_triggers(candidate)
    regime = None
    if "choppy_regime" in macro:
        regime = "choppy" if macro.get("choppy_regime") else "steady"
    return {
        "screen_score": candidate.get("score"),
        "trigger_type": tags[0],
        "triggers": tags,
        "strategy_style": candidate.get("strategy_style"),
        "sector": candidate.get("sector"),
        "industry": candidate.get("industry"),
        "regime": regime,
        "avg_dollar_volume": metrics.get("avg_dollar_vol_20d"),
        # The screen's reasons; a written-up pick replaces this with the card's Catalyst Check / Forensic Thesis.
        "catalyst_summary": "; ".join(str(r) for r in candidate.get("reasons") or []),
    }


class SignalLedger:
    """Persistent SQLite ledger storing surfaced signals and auto-graded forward outcomes."""

    def __init__(self, db_path: Path = LEDGER_DB_PATH, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = read_only
        if read_only:
            return  # the self-check opens an existing ledger and must not create or migrate anything
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
        else:
            conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _names(shadow: bool) -> tuple[str, str]:
        return (SHADOW_SIGNALS_TABLE, SHADOW_GRADES_TABLE) if shadow else (SIGNALS_TABLE, GRADES_TABLE)

    def _relax_conviction(self, sig_t: str, grade_t: str) -> None:
        """One-time rebuild of a signals table whose `conviction` is NOT NULL DEFAULT 3 (no analyst ever gave one;
        every stored 3 was the hard-coded default), so a missing conviction is stored as NULL. Copies every row
        and id in one transaction; conviction itself becomes NULL. Grade rows keep their signal_id."""
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            info = conn.execute(f"PRAGMA table_info({sig_t})").fetchall()
            conv = next((r for r in info if r["name"] == "conviction"), None)
            if conv is None or not conv["notnull"]:
                return
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                tmp = f"{sig_t}__rebuild"
                conn.execute(f"DROP TABLE IF EXISTS {tmp}")
                ddl = _ddl(sig_t, grade_t)
                create_sig = ddl[: ddl.index(");") + 2].replace(f"IF NOT EXISTS {sig_t} (", f"{tmp} (")
                conn.execute(create_sig)
                new_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tmp})").fetchall()}
                keep = [r["name"] for r in info if r["name"] in new_cols and r["name"] != "conviction"]
                cols = ", ".join(keep)
                conn.execute(f"INSERT INTO {tmp} ({cols}) SELECT {cols} FROM {sig_t}")
                before = conn.execute(f"SELECT COUNT(*) FROM {sig_t}").fetchone()[0]
                after = conn.execute(f"SELECT COUNT(*) FROM {tmp}").fetchone()[0]
                if before != after:
                    raise sqlite3.DatabaseError(f"{sig_t} rebuild copied {after} of {before} rows")
                conn.execute(f"DROP TABLE {sig_t}")
                conn.execute(f"ALTER TABLE {tmp} RENAME TO {sig_t}")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _relax_bucket_check(self, sig_t: str, grade_t: str) -> None:
        """One-time rebuild of a signals table whose CHECK constraint only allows buckets (1, 2, 3) so Bucket 4
        (ETF & Multi-Asset Rotation) can be recorded without losing any existing rows, ids, or columns."""
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (sig_t,)
            ).fetchone()
            sql_text = (row["sql"] if row else "") or ""
            if "CHECK(bucket IN (1, 2, 3))" not in sql_text:
                return
            info = conn.execute(f"PRAGMA table_info({sig_t})").fetchall()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                tmp = f"{sig_t}__rebuild_b4"
                conn.execute(f"DROP TABLE IF EXISTS {tmp}")
                ddl = _ddl(sig_t, grade_t)
                create_sig = ddl[: ddl.index(");") + 2].replace(f"IF NOT EXISTS {sig_t} (", f"{tmp} (")
                conn.execute(create_sig)
                new_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tmp})").fetchall()}
                keep = [r["name"] for r in info if r["name"] in new_cols]
                cols = ", ".join(keep)
                conn.execute(f"INSERT INTO {tmp} ({cols}) SELECT {cols} FROM {sig_t}")
                before = conn.execute(f"SELECT COUNT(*) FROM {sig_t}").fetchone()[0]
                after = conn.execute(f"SELECT COUNT(*) FROM {tmp}").fetchone()[0]
                if before != after:
                    raise sqlite3.DatabaseError(f"{sig_t} bucket-4 rebuild copied {after} of {before} rows")
                conn.execute(f"DROP TABLE {sig_t}")
                conn.execute(f"ALTER TABLE {tmp} RENAME TO {sig_t}")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            # user_version 2 = the horizon backfill below has run (a fresh database needs none: it starts empty)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            fresh = not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (SIGNALS_TABLE,)
            ).fetchone()
            for sig_t, grade_t in ((SIGNALS_TABLE, GRADES_TABLE), (SHADOW_SIGNALS_TABLE, SHADOW_GRADES_TABLE)):
                conn.executescript(_ddl(sig_t, grade_t))
                conn.commit()
                self._relax_conviction(sig_t, grade_t)
                self._relax_bucket_check(sig_t, grade_t)
                # The rebuild drops the table's indexes: re-create them (IF NOT EXISTS makes this a no-op otherwise)
                conn.executescript(_ddl(sig_t, grade_t))
                # Non-destructive migrations for databases made by an earlier schema
                scols = {r["name"] for r in conn.execute(f"PRAGMA table_info({sig_t})").fetchall()}
                for col, typ in _SIGNAL_MIGRATIONS:
                    if col not in scols:
                        conn.execute(f"ALTER TABLE {sig_t} ADD COLUMN {col} {typ}")
                if version < 2 and not fresh:
                    # Picks recorded before horizons were stored keep the horizon they were recorded under.
                    conn.execute(
                        f"UPDATE {sig_t} SET horizon_days = CASE bucket WHEN 1 THEN ? WHEN 2 THEN ? ELSE ? END "
                        "WHERE horizon_days IS NULL",
                        (_LEGACY_HORIZONS[1], _LEGACY_HORIZONS[2], _LEGACY_HORIZONS[3]),
                    )
                gcols = {r["name"] for r in conn.execute(f"PRAGMA table_info({grade_t})").fetchall()}
                for col, typ in _GRADE_MIGRATIONS:
                    if col not in gcols:
                        conn.execute(f"ALTER TABLE {grade_t} ADD COLUMN {col} {typ}")
                # A finished day can be recorded only once (step 7)
                conn.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{sig_t}_day ON {sig_t}(run_date, ticker, direction, bucket)"
                )
            self._reports_table(conn)  # which closes a brief already reported (mark_closes_reported)
            if version < 2:
                conn.execute("PRAGMA user_version = 2")
            conn.commit()

    def record_signal(self, signal: dict[str, Any], shadow: bool = False, cfg: UniverseConfig | None = None) -> int:
        """Insert a signal; returns its id, or 0 when the same (run_date, ticker, direction, bucket) exists.

        `conviction` (1-5) and `conviction_reason` come from the analyst's card; absent or out of range is NULL.
        The grading horizon in force today is stored with the pick, so a later config change leaves it alone."""
        sig_t, _ = self._names(shadow)
        conv = signal.get("conviction")
        try:
            conv = int(conv) if conv is not None else None
        except (TypeError, ValueError):
            conv = None
        if conv is not None and not 1 <= conv <= 5:
            conv = None
        horizon = signal.get("horizon_days")
        if not horizon:
            horizon = (cfg or load_universe_config()).grading_horizon_days.get(int(signal["bucket"]), 20)
        triggers = signal.get("triggers")
        with self._connect() as conn:
            cur = conn.execute(
                f"""
                INSERT OR IGNORE INTO {sig_t} (
                    run_date, ticker, direction, bucket, market_cap, ref_price,
                    entry_low, entry_high, stop_price, target_price, reward_risk_ratio,
                    conviction, catalyst_summary, sec_urls_json, critic_warnings,
                    ref_date, setup_hash, model_id,
                    conviction_reason, screen_score, trigger_type, triggers_json, strategy_style,
                    sector, industry, regime, avg_dollar_volume, horizon_days, critic_reviewed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal["run_date"],
                    str(signal["ticker"]).upper(),
                    str(signal["direction"]).upper(),
                    int(signal["bucket"]),
                    signal.get("market_cap"),
                    float(signal["ref_price"]),
                    float(signal["entry_low"]),
                    float(signal["entry_high"]),
                    float(signal["stop_price"]),
                    float(signal["target_price"]),
                    float(signal["reward_risk_ratio"]),
                    conv,
                    str(signal.get("catalyst_summary") or ""),
                    json.dumps(signal.get("sec_urls", [])),
                    str(signal.get("critic_warnings", "")),
                    signal.get("ref_date"),
                    signal.get("setup_hash"),
                    signal.get("model_id"),
                    (signal.get("conviction_reason") or None) if conv is not None else None,
                    signal.get("screen_score"),
                    signal.get("trigger_type"),
                    json.dumps(triggers) if triggers else None,
                    signal.get("strategy_style"),
                    signal.get("sector"),
                    signal.get("industry"),
                    signal.get("regime"),
                    signal.get("avg_dollar_volume"),
                    int(horizon),
                    (int(signal["critic_reviewed"]) if signal.get("critic_reviewed") is not None else None),
                ),
            )
            conn.commit()
            return int(cur.lastrowid) if cur.rowcount else 0

    def has_open_shadow(self, ticker: str, direction: str, bucket: int) -> bool:
        """True while a shadow row for this (ticker, direction, bucket) has not closed."""
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT 1 FROM {SHADOW_SIGNALS_TABLE} s
                LEFT JOIN {SHADOW_GRADES_TABLE} g ON g.signal_id = s.id
                WHERE s.ticker = ? AND s.direction = ? AND s.bucket = ? AND g.exit_date IS NULL
                LIMIT 1
                """,
                (ticker.upper(), direction.upper(), int(bucket)),
            ).fetchone()
        return row is not None

    def record_shadow_candidates(
        self,
        candidates_payload: dict[str, Any],
        run_date: str,
        setup_hash: str | None = None,
        model_id: str | None = None,
    ) -> int:
        """Write every screen candidate (all buckets, both directions) to the shadow tables."""
        added = 0
        for bucket_key in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
            for c in candidates_payload.get("buckets", {}).get(bucket_key, []):
                if self.has_open_shadow(c["ticker"], c["direction"], int(c["bucket"])):
                    continue
                sig = {
                    "run_date": run_date,
                    "ticker": c["ticker"],
                    "direction": c["direction"],
                    "bucket": c["bucket"],
                    "market_cap": c.get("market_cap"),
                    "ref_price": c["ref_price"],
                    "entry_low": c["entry_low"],
                    "entry_high": c["entry_high"],
                    "stop_price": c["stop_price"],
                    "target_price": c["target_price"],
                    "reward_risk_ratio": c["reward_risk_ratio"],
                    "ref_date": (c.get("metrics") or {}).get("as_of"),
                    "setup_hash": setup_hash,
                    "model_id": model_id,
                    **signal_context(c, candidates_payload),
                }
                if self.record_signal(sig, shadow=True):
                    added += 1
        return added

    def is_on_cooldown(
        self,
        ticker: str,
        bucket: int,
        as_of: dt.date,
        cooldown_days: int,
        has_recent_sec_filing: bool = False,
    ) -> bool:
        """Return True if ticker was surfaced in this bucket within `cooldown_days` trading days,
        unless overridden by a fresh SEC 8-K or Form 4 in the last 24 hours. Reads `signals` only.
        """
        if has_recent_sec_filing:
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT run_date FROM signals
                WHERE ticker = ? AND bucket = ?
                ORDER BY run_date DESC LIMIT 1
                """,
                (ticker.upper(), int(bucket)),
            ).fetchone()
        if row is None:
            return False
        last_date = dt.date.fromisoformat(row["run_date"])
        elapsed_td = _trading_days_between(last_date, as_of)
        return elapsed_td < cooldown_days

    def list_signals(self, shadow: bool = False) -> list[dict[str, Any]]:
        sig_t, _ = self._names(shadow)
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM {sig_t} ORDER BY run_date DESC, id DESC").fetchall()
        return [dict(r) for r in rows]

    def _reports_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS closed_reports (signal_id INTEGER PRIMARY KEY, reported_on TEXT NOT NULL)")

    def mark_closes_reported(self, ids: list[int], on: str) -> None:
        """Record that a brief dated `on` (ISO date) reported these closes; a later brief leaves them out. The first
        date is kept, so a same-day re-run still lists them."""
        with self._connect() as conn:
            self._reports_table(conn)
            conn.executemany("INSERT OR IGNORE INTO closed_reports (signal_id, reported_on) VALUES (?, ?)",
                             [(int(i), on) for i in ids])

    def _checks_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS open_pick_checks (signal_id INTEGER PRIMARY KEY, last_checked TEXT)")

    def open_picks(self, before: str, limit: int = 30) -> list[dict[str, Any]]:
        """Recorded picks (not the screen-alone rows) still open and made before `before` (ISO date), for the daily
        open-picks check. Longest-unchecked first (never checked, then oldest check), newest pick breaking a tie, so
        every open pick is covered within ceil(open / limit) days."""
        rows = [r for r in self._open_signals(False) if str(r.get("run_date")) < before]
        with self._connect() as conn:
            self._checks_table(conn)
            last = {int(a): b for a, b in conn.execute("SELECT signal_id, last_checked FROM open_pick_checks")}
        rows.sort(key=lambda r: (str(r.get("run_date")), int(r.get("id") or 0)), reverse=True)
        rows.sort(key=lambda r: last.get(int(r["id"])) or "")  # stable: keeps newest-first within a tie
        keep = ("id", "run_date", "ticker", "direction", "bucket", "ref_price", "entry_low", "entry_high",
                "stop_price", "target_price", "conviction", "catalyst_summary", "horizon_days")
        out = []
        for r in rows[:limit]:
            item = {k: r.get(k) for k in keep}
            item["last_checked"] = last.get(int(r["id"]))
            out.append(item)
        return out

    def mark_picks_checked(self, ids: list[int], on: str) -> None:
        """Record that these open picks were news-checked on `on` (ISO date)."""
        with self._connect() as conn:
            self._checks_table(conn)
            conn.executemany("INSERT OR REPLACE INTO open_pick_checks (signal_id, last_checked) VALUES (?, ?)",
                             [(int(i), on) for i in ids])

    def _open_signals(self, shadow: bool) -> list[dict[str, Any]]:
        sig_t, grade_t = self._names(shadow)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.* FROM {sig_t} s
                LEFT JOIN {grade_t} g ON g.signal_id = s.id
                WHERE g.exit_date IS NULL
                ORDER BY s.id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def grade_ledger(
        self,
        series_fetcher: BarFetcher,
        as_of: dt.date,
        shadow: bool = False,
        cfg: UniverseConfig | None = None,
    ) -> int:
        """Grade every open signal in one table set with `series_fetcher(ticker, start_date_iso)`.

        Closed signals (non-null exit_date) are skipped, so their grade row is never rewritten.
        """
        return self.grade_all(series_fetcher, as_of, cfg=cfg, include_shadow=False, only_shadow=shadow)

    def grade_all(
        self,
        series_fetcher: BarFetcher,
        as_of: dt.date,
        cfg: UniverseConfig | None = None,
        include_shadow: bool = True,
        only_shadow: bool = False,
    ) -> int:
        """Grade signals and (by default) shadow signals, fetching each ticker's bars once per pass."""
        config = cfg or load_universe_config()
        sets: list[tuple[bool, list[dict[str, Any]]]] = []
        if not only_shadow:
            sets.append((False, self._open_signals(False)))
        if include_shadow or only_shadow:
            sets.append((True, self._open_signals(True)))
        # Closed signals still short of Ted's 20-day stats: only those columns are filled in, never the verdict.
        backfill = [] if only_shadow else self._closed_missing_ted_stats(as_of)
        if not any(rows for _, rows in sets) and not backfill:
            return 0

        # One fetch per distinct ticker, from LOOKBACK_DAYS before that ticker's earliest open ref_date (or run_date),
        # so the 20 sessions before the pick are there to read its dollar volume.
        starts: dict[str, str] = {}
        for rows in [r for _, r in sets] + [backfill]:
            for s in rows:
                ref = dt.date.fromisoformat(str(s.get("ref_date") or s["run_date"]))
                start = (ref - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
                t = s["ticker"]
                starts[t] = min(starts.get(t, start), start)
        bench = config.grading_benchmark
        earliest = min(starts.values())
        starts[bench] = earliest
        starts[SPY] = min(starts.get(SPY, earliest), earliest)
        cache: dict[str, list[dict[str, Any]]] = {}
        for t, start in starts.items():
            cache[t] = sorted(series_fetcher(t, start), key=lambda b: b["date"])
        spy_bars = cache.get(SPY, [])

        graded = 0
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as conn:
            for shadow, rows in sets:
                _, grade_t = self._names(shadow)
                for sig in rows:
                    bars = cache.get(sig["ticker"], [])
                    res = evaluate_signal(sig, bars, cache.get(bench, []), config)
                    legacy = self._legacy_fields(sig, bars, res, cache.get(bench, []), spy_bars)
                    conn.execute(
                        f"""
                        INSERT INTO {grade_t} (
                            signal_id, ret_1d, ret_5d, ret_20d, ret_60d, alpha_spy_20d, alpha_iwm_20d,
                            max_favorable_excursion, max_adverse_excursion,
                            latest_price, latest_date, latest_ret, outcome_status, graded_at,
                            entry_date, entry_fill, exit_date, exit_fill, excess_after_cost,
                            grade_flag, verdict, entry_in_zone, bench_ret, market_rel_after_cost,
                            cost_per_side, split_factor, price_basis
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(signal_id) DO UPDATE SET
                            ret_1d = excluded.ret_1d, ret_5d = excluded.ret_5d,
                            ret_20d = excluded.ret_20d, ret_60d = excluded.ret_60d,
                            alpha_spy_20d = excluded.alpha_spy_20d,
                            alpha_iwm_20d = excluded.alpha_iwm_20d,
                            max_favorable_excursion = excluded.max_favorable_excursion,
                            max_adverse_excursion = excluded.max_adverse_excursion,
                            latest_price = excluded.latest_price, latest_date = excluded.latest_date,
                            latest_ret = excluded.latest_ret, outcome_status = excluded.outcome_status,
                            graded_at = excluded.graded_at, entry_date = excluded.entry_date,
                            entry_fill = excluded.entry_fill, exit_date = excluded.exit_date,
                            exit_fill = excluded.exit_fill, excess_after_cost = excluded.excess_after_cost,
                            grade_flag = excluded.grade_flag, verdict = excluded.verdict,
                            entry_in_zone = excluded.entry_in_zone, bench_ret = excluded.bench_ret,
                            market_rel_after_cost = excluded.market_rel_after_cost,
                            cost_per_side = excluded.cost_per_side, split_factor = excluded.split_factor,
                            price_basis = excluded.price_basis
                        """,
                        (
                            sig["id"],
                            legacy["ret_1d"], legacy["ret_5d"], legacy["ret_20d"], legacy["ret_60d"],
                            legacy["alpha_spy_20d"], legacy["alpha_iwm_20d"], legacy["mfe"], legacy["mae"],
                            legacy["latest_price"], legacy["latest_date"], legacy["latest_ret"],
                            legacy["outcome_status"], now_iso,
                            res["entry_date"], res["entry_fill"], res["exit_date"], res["exit_fill"],
                            res["excess_after_cost"], res["grade_flag"], res["verdict"],
                            res["entry_in_zone"], res["bench_ret"], res["market_rel_after_cost"],
                            res["cost_per_side"], res["split_factor"], res["price_basis"],
                        ),
                    )
                    graded += 1
            for sig in backfill:
                legacy = self._legacy_fields(sig, cache.get(sig["ticker"], []), {}, cache.get(bench, []), spy_bars)
                # Ted's raw-move columns only; the verdict, excess and every other grade field stay frozen.
                conn.execute(
                    f"""
                    UPDATE {GRADES_TABLE} SET ret_1d = ?, ret_5d = ?, ret_20d = ?, ret_60d = ?, alpha_iwm_20d = ?,
                           alpha_spy_20d = ?
                    WHERE signal_id = ? AND exit_date IS NOT NULL
                    """,
                    (legacy["ret_1d"], legacy["ret_5d"], legacy["ret_20d"], legacy["ret_60d"],
                     legacy["alpha_iwm_20d"], legacy["alpha_spy_20d"], sig["id"]),
                )
            conn.commit()
        return graded

    def _closed_missing_ted_stats(self, as_of: dt.date) -> list[dict[str, Any]]:
        """Closed signals from the last 30 days (Ted's scorecard window) whose 5- or 20-day return is not filled yet."""
        cutoff = (as_of - dt.timedelta(days=30)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.* FROM {SIGNALS_TABLE} s
                JOIN {GRADES_TABLE} g ON g.signal_id = s.id
                WHERE g.exit_date IS NOT NULL AND s.run_date >= ?
                  AND (g.ret_5d IS NULL OR g.ret_20d IS NULL OR g.alpha_iwm_20d IS NULL OR g.alpha_spy_20d IS NULL)
                  AND g.verdict != 'VOID'
                ORDER BY s.id ASC
                """,
                (cutoff,),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _legacy_fields(
        sig: dict[str, Any],
        all_bars: list[dict[str, Any]],
        res: dict[str, Any],
        bench_bars: list[dict[str, Any]] | None = None,
        spy_bars: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Raw signed returns from the ref price (used by the previous-day panel), Ted's 20-day alpha vs IWM and
        vs SPY (signed 20-day return minus the index's close-to-close return over the same days, as in his
        store.py) and outcome status. The ref price is rescaled for any split after the ref date."""
        direction = sig["direction"]
        p0 = float(sig["ref_price"]) / _split_scale(all_bars, str(sig.get("ref_date") or sig["run_date"]))
        bars = [b for b in all_bars if b["date"] > sig["run_date"]]

        def _ret_at(idx: int) -> float | None:
            if len(bars) >= idx:
                return round(signed_return(direction, p0, float(bars[idx - 1]["close"])), 6)
            return None

        mfe = mae = 0.0
        for b in bars:
            hi, lo = float(b["high"]), float(b["low"])
            if direction == "LONG":
                mfe, mae = max(mfe, (hi - p0) / p0), min(mae, (lo - p0) / p0)
            else:
                mfe, mae = max(mfe, (p0 - lo) / p0), min(mae, (p0 - hi) / p0)
        status = {"stop": "STOPPED_OUT", "target": "HIT_TARGET", "horizon": "TIME_EXPIRED", "data_gap": "TIME_EXPIRED"}.get(
            res.get("exit_reason") or "", "OPEN"
        )
        ret_20d = _ret_at(20)

        def _alpha(index_bars: list[dict[str, Any]] | None) -> float | None:
            if ret_20d is None or not index_bars:
                return None
            closes = {b["date"]: float(b["close"]) for b in index_bars}
            # The index starts on the same day the stock's return starts (its ref close on ref_date), or the last
            # index close on or before it.
            start = str(sig.get("ref_date") or sig["run_date"])
            before = [d for d in closes if d <= start]
            i0, i20 = (closes[max(before)] if before else None), closes.get(bars[19]["date"])
            if i0 and i20:
                return round(ret_20d - (i20 - i0) / i0, 6)
            return None

        out: dict[str, Any] = {
            "ret_1d": _ret_at(1),
            "ret_5d": _ret_at(5),
            "ret_20d": ret_20d,
            "ret_60d": _ret_at(60),
            "alpha_iwm_20d": _alpha(bench_bars),
            "alpha_spy_20d": _alpha(spy_bars),
            "mfe": round(mfe, 6),
            "mae": round(mae, 6),
            "latest_price": None,
            "latest_date": None,
            "latest_ret": None,
            "outcome_status": status,
        }
        if bars:
            latest = bars[-1]
            out["latest_price"] = round(float(latest["close"]), 4)
            out["latest_date"] = str(latest["date"])
            out["latest_ret"] = round(signed_return(direction, p0, out["latest_price"]), 6)
        return out

    def get_previous_day_accuracy(self, as_of: dt.date) -> dict[str, Any]:
        """Show how the most recent prior run_date (< as_of) is doing; verdicts are the benchmark verdicts."""
        as_of_iso = as_of.isoformat()
        with self._connect() as conn:
            prev_row = conn.execute(
                "SELECT MAX(run_date) AS prev_date FROM signals WHERE run_date < ?",
                (as_of_iso,),
            ).fetchone()
            prev_date = prev_row["prev_date"] if prev_row and prev_row["prev_date"] else None
            if not prev_date:
                return {
                    "as_of": as_of_iso,
                    "previous_run_date": None,
                    "total_recommendations": 0,
                    "evaluated_count": 0,
                    "beat_rate_pct": None,
                    "mean_excess_pct": None,
                    **_ted_direction_stats([], []),
                    "items": [],
                    "closed_since_last_brief": [],
                    "plain_english_summary": "No prior-day recommendations recorded yet—today's picks will be graded automatically once they close.",
                }
            rows = conn.execute(
                """
                SELECT s.id, s.run_date, s.ticker, s.direction, s.bucket, s.ref_price,
                       g.latest_price, g.latest_date, g.latest_ret, g.outcome_status,
                       g.verdict, g.excess_after_cost, g.ret_1d, g.market_rel_after_cost, g.grade_flag
                FROM signals s
                LEFT JOIN signal_grades g ON g.signal_id = s.id
                WHERE s.run_date = ?
                ORDER BY s.id ASC
                """,
                (prev_date,),
            ).fetchall()
            # On a morning after a run with picks, those picks have usually not entered yet (entry is the next open).
            # What can be graded is the older picks that closed and no earlier brief reported (a brief marks them
            # with mark_closes_reported). A close can be found late (a data gap is dated back to the last bar), so
            # the window is "not yet reported", never an exit-date cutoff. A reader never writes: a ledger made before
            # the receipts table existed simply has no receipts yet.
            has_receipts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'closed_reports'"
            ).fetchone() is not None
            unreported = ("AND NOT EXISTS (SELECT 1 FROM closed_reports cr WHERE cr.signal_id = s.id AND cr.reported_on < ?)"
                          if has_receipts else "")
            closed_rows = conn.execute(
                f"""
                SELECT s.id, s.run_date, s.ticker, s.direction, s.bucket, g.exit_date, g.outcome_status,
                       g.verdict, g.excess_after_cost, g.market_rel_after_cost, g.grade_flag
                FROM signals s
                JOIN signal_grades g ON g.signal_id = s.id
                WHERE g.exit_date IS NOT NULL AND g.exit_date < ? AND s.run_date < ? {unreported}
                ORDER BY g.exit_date ASC, s.id ASC
                """,
                (as_of_iso, prev_date, as_of_iso) if has_receipts else (as_of_iso, prev_date),
            ).fetchall()

        closed_since = [
            {
                "signal_id": int(r["id"]),
                "ticker": r["ticker"],
                "direction": r["direction"],
                "bucket": int(r["bucket"]),
                "picked_on": r["run_date"],
                "closed_on": r["exit_date"],
                "how_closed": _how_closed(r),
                "gradable": r["verdict"] in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None
                            and not _suspect_prices(r),
                "verdict": r["verdict"],
                "excess_pct": round(float(r["excess_after_cost"]) * 100.0, 2) if r["excess_after_cost"] is not None else None,
                **_short_market_verdict(r),
            }
            for r in closed_rows
        ]

        items: list[dict[str, Any]] = []
        excesses: list[float] = []
        beats = 0
        for r in rows:
            verdict = r["verdict"] or "PENDING"
            if verdict in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None:
                excesses.append(float(r["excess_after_cost"]))
                beats += 1 if verdict == "BEAT" else 0
            items.append(
                {
                    "signal_id": int(r["id"]),
                    "ticker": r["ticker"],
                    "direction": r["direction"],
                    "bucket": int(r["bucket"]),
                    "ref_price": round(float(r["ref_price"]), 2),
                    "latest_price": round(float(r["latest_price"]), 2) if r["latest_price"] is not None else None,
                    "latest_date": r["latest_date"],
                    "next_day_return_pct": round(float(r["latest_ret"]) * 100.0, 2) if r["latest_ret"] is not None else None,
                    "excess_pct": round(float(r["excess_after_cost"]) * 100.0, 2) if r["excess_after_cost"] is not None else None,
                    "verdict": verdict,
                    # Shorts are judged on whether they fell more than the market (review item 6), never on
                    # holding IWM long: that is their verdict for the prior-day review.
                    **_short_market_verdict(r),
                    "outcome_status": r["outcome_status"] or "OPEN",
                }
            )
        # Longs only: the measure against holding IWM is the longs' test (shorts carry verdict_vs_market)
        long_x = [float(r["excess_after_cost"]) for r in rows if r["direction"] == "LONG"
                  and (r["verdict"] or "") in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None]
        long_stats = {
            "long_beat_rate_pct": round(sum(1 for x in long_x if x > 0) / len(long_x) * 100.0, 1) if long_x else None,
            "long_mean_excess_pct": round(sum(long_x) / len(long_x) * 100.0, 2) if long_x else None,
        }
        beat_rate = round(beats / len(excesses) * 100.0, 1) if excesses else None
        mean_excess = round(sum(excesses) / len(excesses) * 100.0, 2) if excesses else None
        if excesses:
            summary = (
                f"From {prev_date}'s {len(items)} picks, {len(excesses)} have closed: {beats} beat IWM after costs "
                f"(average {mean_excess:+.2f}% vs IWM). The rest are still open."
            )
        else:
            n = len(items)
            summary = f"{n} pick{'' if n == 1 else 's'} from {prev_date} still open; first grade once {'it closes' if n == 1 else 'they close'}."
        if closed_since:
            summary += f" Closed since then: {'; '.join(_closed_phrase(c) for c in closed_since)}."
        # Ted's next-day direction stats, shown alongside the benchmark verdict (Daniel, 2026-12-03).
        signed = [
            (r["direction"], float(r["ret_1d"] if r["ret_1d"] is not None else r["latest_ret"]))
            for r in rows
            if (r["ret_1d"] is not None or r["latest_ret"] is not None) and not _suspect_prices(r)
        ]
        ted = _ted_direction_stats([x for d, x in signed if d == "LONG"], [x for d, x in signed if d == "SHORT"])
        if ted["evaluated_direction_count"]:
            summary += (
                f" Next day, {ted['hits']} of {ted['evaluated_direction_count']} moved the predicted way "
                f"({ted['hit_rate_pct']:.1f}% hit rate, average {ted['avg_signed_return_pct']:+.2f}%, "
                f"profit factor {ted['profit_factor']}); that ignores costs and IWM."
            )
        return {
            "as_of": as_of_iso,
            "previous_run_date": prev_date,
            "total_recommendations": len(items),
            "evaluated_count": len(excesses),
            "beat_rate_pct": beat_rate,
            "mean_excess_pct": mean_excess,
            **long_stats,
            **ted,
            "items": items,
            "closed_since_last_brief": closed_since,
            "plain_english_summary": summary,
        }

    def _closed_rows(self, shadow: bool) -> list[sqlite3.Row]:
        sig_t, grade_t = self._names(shadow)
        with self._connect() as conn:
            return conn.execute(
                f"""
                SELECT s.id, s.run_date, s.bucket, s.direction, s.setup_hash, s.model_id,
                       s.conviction, s.trigger_type, s.triggers_json, s.critic_reviewed,
                       g.entry_date, g.exit_date, g.excess_after_cost, g.verdict, g.grade_flag,
                       g.entry_in_zone, g.market_rel_after_cost
                FROM {sig_t} s
                JOIN {grade_t} g ON g.signal_id = s.id
                WHERE g.exit_date IS NOT NULL
                """
            ).fetchall()

    def _all_rows(self, shadow: bool) -> list[sqlite3.Row]:
        sig_t, _ = self._names(shadow)
        with self._connect() as conn:
            return conn.execute(f"SELECT id, run_date, bucket, setup_hash, model_id FROM {sig_t}").fetchall()

    def get_scorecard(
        self,
        as_of: dt.date,
        cfg: UniverseConfig | None = None,
        setup_hash: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        """All closed signals ever, per bucket, plus the current-setup and screen-alone lines."""
        config = cfg or load_universe_config()
        mc, md = config.judging_min_closed, config.judging_min_entry_dates
        closed = self._closed_rows(False)
        shadow_closed = self._closed_rows(True)
        all_rows = self._all_rows(False)

        by_bucket: dict[str, dict[str, Any]] = {}
        for bucket in (1, 2, 3, 4):
            b_closed = [r for r in closed if int(r["bucket"]) == bucket]
            graded = [r for r in b_closed if r["verdict"] in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None]
            excesses = [float(r["excess_after_cost"]) for r in graded]
            n = len(graded)
            beats = sum(1 for r in graded if r["verdict"] == "BEAT")

            def _side(direction: str) -> dict[str, Any]:
                xs = [float(r["excess_after_cost"]) for r in graded if r["direction"] == direction]
                return {"n": len(xs), "mean": (sum(xs) / len(xs)) if xs else None}

            def _read(rows: list[Any], words: tuple[str, str, str] | None = None) -> dict[str, Any]:
                vals = [(r, _judged(r)) for r in rows]
                vals = [(r, v) for r, v in vals if v is not None]
                kw = {"words": words} if words else {}
                return judge_reading([v for _, v in vals], {r["entry_date"] for r, _ in vals if r["entry_date"]},
                                     mc, md, **kw)

            longs = [r for r in graded if r["direction"] == "LONG"]
            shorts = [r for r in graded if r["direction"] == "SHORT"]
            short_side = _side("SHORT")
            mr = [float(r["market_rel_after_cost"]) for r in shorts if r["market_rel_after_cost"] is not None]
            short_side["mean_market_rel"] = (sum(mr) / len(mr)) if mr else None
            short_side["vs_market"] = _read(shorts, SHORT_MARKET_WORDS)
            long_side = _side("LONG")
            long_side["vs_iwm"] = _read(longs)
            in_zone = [r for r in graded if r["entry_in_zone"] == 1]
            entry: dict[str, Any] = {
                "n_closed": n,
                "n_beat": beats,
                "pct_beat": round(beats / n * 100.0, 1) if n else None,
                "mean_excess": (sum(excesses) / n) if n else None,
                "too_few": n < mc,
                "min_closed": mc,
                "no_entry": sum(1 for r in b_closed if r["verdict"] == "NO_ENTRY"),
                "data_gap": sum(1 for r in graded if r["grade_flag"] == "data_gap"),
                "void": sum(1 for r in b_closed if r["verdict"] == VOID),
                "long": long_side,
                "short": short_side,
                "short_note": "paper only: borrowing cost and availability are not modelled",
                # Item 11: every pick is entered at the next open; this splits out the ones that opened in the zone.
                "fill": {
                    "all": _read(graded),
                    "inside_zone": _read(in_zone),
                    "outside_zone_n": sum(1 for r in graded if r["entry_in_zone"] == 0),
                },
                "current_setup": None,
                "screen_alone": None,
            }
            entry["critic_line"] = _critic_line(bucket, long_side["vs_iwm"], short_side["vs_market"])
            if setup_hash is not None:
                in_setup = [
                    r for r in graded if r["setup_hash"] == setup_hash and r["model_id"] == model_id
                ]
                since_rows = [
                    r for r in all_rows
                    if int(r["bucket"]) == bucket and r["setup_hash"] == setup_hash and r["model_id"] == model_id
                ]
                reading = judge_reading(
                    [float(r["excess_after_cost"]) for r in in_setup],
                    {r["entry_date"] for r in in_setup if r["entry_date"]},
                    mc,
                    md,
                )
                reading["since"] = min((r["run_date"] for r in since_rows), default=None)
                reading["since_text"] = (
                    f"setup since {reading['since']}" if reading["since"] else "new setup, no picks yet"
                )
                entry["current_setup"] = reading
                entry["current_setup_critic_line"] = _critic_line(
                    bucket,
                    _read([r for r in in_setup if r["direction"] == "LONG"]),
                    _read([r for r in in_setup if r["direction"] == "SHORT"], SHORT_MARKET_WORDS),
                    "current setup",
                )
            s_graded = [
                r for r in shadow_closed
                if int(r["bucket"]) == bucket and r["verdict"] in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None
            ]
            entry["screen_alone"] = judge_reading(
                [float(r["excess_after_cost"]) for r in s_graded],
                {r["entry_date"] for r in s_graded if r["entry_date"]},
                mc,
                md,
            )
            entry["screen_alone"]["has_rows"] = any(int(r["bucket"]) == bucket for r in self._all_rows(True))
            by_bucket[f"bucket_{bucket}"] = entry

        # Which reasons work (items 4 and 14): every bucket together, longs judged against holding IWM and shorts on
        # whether they fell more than IWM, both after costs.
        graded_all = [r for r in closed if r["verdict"] in ("BEAT", "LAGGED") and r["excess_after_cost"] is not None]

        def _group(rows: list[Any]) -> dict[str, Any]:
            vals = [(r, _judged(r)) for r in rows]
            vals = [(r, v) for r, v in vals if v is not None]
            return judge_reading([v for _, v in vals], {r["entry_date"] for r, _ in vals if r["entry_date"]}, mc, md)

        by_conviction: dict[str, Any] = {}
        for level in ("1", "2", "3", "4", "5", "not given"):
            rows = [r for r in graded_all
                    if (str(r["conviction"]) if r["conviction"] is not None else "not given") == level]
            if rows:
                by_conviction[level] = _group(rows)
        tags: dict[str, list[Any]] = {}
        for r in graded_all:
            for tag in _row_triggers(r):
                tags.setdefault(tag, []).append(r)
        by_trigger = {tag: _group(rows) for tag, rows in sorted(tags.items())}
        by_review: dict[str, Any] = {}
        for label, want in (("reviewed by the critic", 1), ("not reviewed (analyst's card)", 0)):
            rows = [r for r in graded_all if (1 if r["critic_reviewed"] is None else int(r["critic_reviewed"])) == want]
            if rows:
                by_review[label] = _group(rows)

        return {
            "as_of": as_of.isoformat(),
            "buckets": by_bucket,
            "by_conviction": by_conviction,
            "by_trigger": by_trigger,
            "by_review": by_review,
            "breakdown_note": (
                "Longs are judged against holding IWM and shorts on whether they fell more than IWM, both after "
                "costs. A pick with two triggers counts under both."
            ),
            "ted_30d": self.get_30d_scorecard(as_of),
        }

    def get_30d_scorecard(self, as_of: dt.date) -> dict[str, Any]:
        """Ted's 30-day scorecard per bucket (his store.py, unchanged math): Win %, Avg R-multiple, mean 5-day
        return and mean 20-day alpha vs IWM. Raw returns from the ref price, no costs. A pick whose price history was
        re-stated (VOID, or price_anomaly while it is retried) is counted in total_signals but left out of every
        figure, as in the main scorecard (`suspect_prices_left_out`)."""
        cutoff = (as_of - dt.timedelta(days=30)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.bucket, s.reward_risk_ratio, g.ret_5d, g.ret_20d,
                       g.alpha_iwm_20d, g.outcome_status, g.verdict, g.grade_flag
                FROM {SIGNALS_TABLE} s
                LEFT JOIN {GRADES_TABLE} g ON g.signal_id = s.id
                WHERE s.run_date >= ?
                """,
                (cutoff,),
            ).fetchall()

        by_bucket: dict[str, dict[str, Any]] = {}
        for bucket in (1, 2, 3, 4):
            all_rows = [r for r in rows if int(r["bucket"]) == bucket]
            b_rows = [r for r in all_rows if not _suspect_prices(r)]
            closed = [r for r in b_rows if r["outcome_status"] in {"HIT_TARGET", "STOPPED_OUT", "TIME_EXPIRED"}]
            wins = [r for r in closed if r["outcome_status"] == "HIT_TARGET" or (r["outcome_status"] == "TIME_EXPIRED" and (r["ret_5d"] or 0) > 0)]
            r_mults = []
            for r in closed:
                if r["outcome_status"] == "HIT_TARGET":
                    r_mults.append(float(r["reward_risk_ratio"]))
                elif r["outcome_status"] == "STOPPED_OUT":
                    r_mults.append(-1.0)
            ret5s = [float(r["ret_5d"]) for r in b_rows if r["ret_5d"] is not None]
            alpha20s = [float(r["alpha_iwm_20d"]) for r in b_rows if r["alpha_iwm_20d"] is not None]

            by_bucket[f"bucket_{bucket}"] = {
                "total_signals": len(all_rows),
                "suspect_prices_left_out": len(all_rows) - len(b_rows),
                "closed_signals": len(closed),
                "win_pct": round((len(wins) / len(closed)) * 100.0, 1) if closed else None,
                "avg_r_multiple": round(sum(r_mults) / len(r_mults), 2) if r_mults else None,
                "mean_ret_5d_pct": round((sum(ret5s) / len(ret5s)) * 100.0, 2) if ret5s else None,
                "mean_alpha_iwm_20d_pct": round((sum(alpha20s) / len(alpha20s)) * 100.0, 2) if alpha20s else None,
            }

        return {"window_days": 30, "as_of": as_of.isoformat(), "buckets": by_bucket}

    def pending_report(self, as_of: dt.date, cfg: UniverseConfig | None = None) -> dict[str, Any]:
        """Open signals past their horizon (+10 trading days) and price_anomaly rows, for the self-check."""
        config = cfg or load_universe_config()
        overdue: list[str] = []
        anomalies: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*, g.grade_flag, g.exit_date
                FROM signals s LEFT JOIN signal_grades g ON g.signal_id = s.id
                WHERE g.exit_date IS NULL OR g.signal_id IS NULL
                """
            ).fetchall()  # s.*: the read-only self-check may open a ledger the next run has not migrated yet
        for r in rows:
            if r["grade_flag"] == "price_anomaly":
                anomalies.append(r["ticker"])
            horizon = horizon_for(dict(r), config)
            elapsed = _trading_days_between(dt.date.fromisoformat(r["run_date"]), as_of)
            if elapsed > horizon + 10:
                overdue.append(r["ticker"])
        return {"overdue": sorted(set(overdue)), "anomalies": sorted(set(anomalies))}
