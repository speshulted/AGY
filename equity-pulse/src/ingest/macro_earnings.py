"""Macro regime (VIX, 10-year yield, IWM trend) and per-ticker earnings: dates, last surprise, estimate revisions,
and the reaction to the last report.

Sources (review item 9, 2026-12-03): VIX from Yahoo's ^VIX (no key; FRED VIXCLS as the fallback), the 10-year yield
from FRED, earnings dates and the last surprise from Finnhub's free calendar (rate-limited to its 60 calls a minute),
and estimate revisions from Yahoo's EPS trend (Finnhub's estimate endpoint is paid: it answered 403 on the free key,
probed 2026-12-03). A value that could not be read is marked unknown with the reason, never guessed.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable

import requests

from src.config import load_env

_http_get: Callable[..., Any] = requests.get  # tests replace this


@dataclass
class MacroContext:
    as_of: str
    vix: float | None = None
    ten_year_yield: float | None = None
    iwm_close: float | None = None
    iwm_sma50: float | None = None
    iwm_below_sma50: bool = False
    choppy_regime: bool = False
    notes: list[str] | None = None
    vix_source: str | None = None   # "yahoo ^VIX" | "FRED VIXCLS" | None (unavailable; see notes)
    vix_as_of: str | None = None
    hy_credit_spread: float | None = None        # FRED BAMLH0A0HYM2 (US High Yield OAS, %)
    yield_curve_2s10s: float | None = None       # FRED T10Y2Y (10Y - 2Y Treasury spread, %)
    usd_broad_index: float | None = None         # FRED DTWEXBGS (Nominal Broad US Dollar Index)
    hy_spread_percentile_1y: float | None = None
    credit_stress: bool = False                  # True when HY OAS >= 4.5%
    upcoming_macro_events: list[dict[str, Any]] | None = None
    market_breadth: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Scheduled high-impact U.S. macro release dates (FOMC rate decisions, CPI, PCE) for 2025-2027.
# NFP (Employment Situation) is computed deterministically as the first Friday of each month.
_KNOWN_MACRO_DATES: tuple[tuple[str, str, str], ...] = (
    # 2026 FOMC Rate Decisions (2:00 PM ET)
    ("2026-01-28", "FOMC Rate Decision", "14:00 ET"),
    ("2026-03-18", "FOMC Rate Decision", "14:00 ET"),
    ("2026-04-29", "FOMC Rate Decision", "14:00 ET"),
    ("2026-06-17", "FOMC Rate Decision", "14:00 ET"),
    ("2026-07-29", "FOMC Rate Decision", "14:00 ET"),
    ("2026-09-16", "FOMC Rate Decision", "14:00 ET"),
    ("2026-10-28", "FOMC Rate Decision", "14:00 ET"),
    ("2026-12-09", "FOMC Rate Decision", "14:00 ET"),
    # 2027 FOMC Rate Decisions (2:00 PM ET)
    ("2027-01-27", "FOMC Rate Decision", "14:00 ET"),
    ("2027-03-17", "FOMC Rate Decision", "14:00 ET"),
    ("2027-04-28", "FOMC Rate Decision", "14:00 ET"),
    ("2027-06-09", "FOMC Rate Decision", "14:00 ET"),
    ("2027-07-28", "FOMC Rate Decision", "14:00 ET"),
    ("2027-09-15", "FOMC Rate Decision", "14:00 ET"),
    ("2027-10-27", "FOMC Rate Decision", "14:00 ET"),
    ("2027-12-08", "FOMC Rate Decision", "14:00 ET"),
    # Late 2026 - 2027 CPI & PCE Releases (8:30 AM ET)
    ("2026-12-10", "US CPI Inflation", "08:30 ET"),
    ("2026-12-23", "US PCE Inflation", "08:30 ET"),
    ("2027-01-13", "US CPI Inflation", "08:30 ET"),
    ("2027-01-29", "US PCE Inflation", "08:30 ET"),
    ("2027-02-10", "US CPI Inflation", "08:30 ET"),
    ("2027-02-26", "US PCE Inflation", "08:30 ET"),
    ("2027-03-10", "US CPI Inflation", "08:30 ET"),
    ("2027-03-26", "US PCE Inflation", "08:30 ET"),
    ("2027-04-13", "US CPI Inflation", "08:30 ET"),
    ("2027-04-30", "US PCE Inflation", "08:30 ET"),
    ("2027-05-12", "US CPI Inflation", "08:30 ET"),
    ("2027-05-28", "US PCE Inflation", "08:30 ET"),
    ("2027-06-10", "US CPI Inflation", "08:30 ET"),
    ("2027-06-25", "US PCE Inflation", "08:30 ET"),
    ("2027-07-14", "US CPI Inflation", "08:30 ET"),
    ("2027-07-30", "US PCE Inflation", "08:30 ET"),
    ("2027-08-11", "US CPI Inflation", "08:30 ET"),
    ("2027-08-27", "US PCE Inflation", "08:30 ET"),
    ("2027-09-14", "US CPI Inflation", "08:30 ET"),
    ("2027-09-30", "US PCE Inflation", "08:30 ET"),
    ("2027-10-13", "US CPI Inflation", "08:30 ET"),
    ("2027-10-29", "US PCE Inflation", "08:30 ET"),
    ("2027-11-10", "US CPI Inflation", "08:30 ET"),
    ("2027-11-24", "US PCE Inflation", "08:30 ET"),
    ("2027-12-10", "US CPI Inflation", "08:30 ET"),
    ("2027-12-23", "US PCE Inflation", "08:30 ET"),
)


def _first_friday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 1)
    offset = (4 - d.weekday()) % 7
    return d + dt.timedelta(days=offset)


def get_upcoming_macro_events(as_of: dt.date, horizon_days: int = 3) -> list[dict[str, Any]]:
    """Return scheduled high-impact U.S. macro releases (FOMC, CPI, PCE, NFP) within `horizon_days` calendar days."""
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    end = as_of + dt.timedelta(days=max(0, horizon_days))

    for date_str, label, release_time in _KNOWN_MACRO_DATES:
        d = dt.date.fromisoformat(date_str)
        if as_of <= d <= end:
            events.append({"date": date_str, "event": label, "time": release_time, "days_away": (d - as_of).days})
            seen.add((date_str, label))

    # Deterministic Nonfarm Payrolls (first Friday of month; shifted to second Friday if Jan 1 is Friday)
    for delta_month in (0, 1):
        y = as_of.year + (as_of.month - 1 + delta_month) // 12
        m = (as_of.month - 1 + delta_month) % 12 + 1
        nfp = _first_friday(y, m)
        if m == 1 and nfp.day == 1:
            nfp = nfp + dt.timedelta(days=7)
        if as_of <= nfp <= end:
            d_str = nfp.isoformat()
            if (d_str, "US Nonfarm Payrolls (NFP)") not in seen:
                events.append({
                    "date": d_str,
                    "event": "US Nonfarm Payrolls (NFP)",
                    "time": "08:30 ET",
                    "days_away": (nfp - as_of).days,
                })
    events.sort(key=lambda e: (e["date"], e["event"]))
    return events


def _fetch_fred_latest(series_id: str, api_key: str, timeout: float = 10.0) -> float | None:
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": 5,
    }
    try:
        resp = _http_get(url, params=params, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise requests.RequestException(f"FRED {series_id} request failed ({type(exc).__name__})") from None
    for obs in resp.json().get("observations", []):
        val = obs.get("value", ".")
        if val != ".":
            try:
                return float(val)
            except ValueError:
                continue
    return None


def fetch_vix_yahoo(now: dt.datetime | None = None) -> tuple[float | None, str | None]:
    """Last completed-session ^VIX close from Yahoo (no key). A mid-session run uses yesterday's close."""
    import yfinance as yf

    from src.ingest.market_data import drop_in_progress_bar

    df = yf.download("^VIX", period="10d", interval="1d", auto_adjust=False, progress=False)
    if df is None or df.empty:
        return None, None
    df, _ = drop_in_progress_bar(df, now)
    closes = df["Close"]
    if hasattr(closes, "columns"):  # yfinance returns a one-column frame per ticker
        closes = closes.iloc[:, 0]
    closes = closes.dropna()
    if closes.empty:
        return None, None
    return round(float(closes.iloc[-1]), 2), closes.index[-1].strftime("%Y-%m-%d")


def fetch_macro_context(
    as_of: dt.date,
    iwm_close: float | None = None,
    iwm_sma50: float | None = None,
    vix_fetcher: Callable[[], tuple[float | None, str | None]] | None = None,
    research_cache: Any = None,
    market_breadth: dict[str, Any] | None = None,
) -> MacroContext:
    """Regime: VIX (Yahoo, else FRED), 10Y yield, HY credit spread, 2s10s curve, USD index (FRED when keyed),
    IWM vs 50-day SMA, scheduled macro event guard, and optional 5,000-stock breadth.
    Choppy = VIX above 25 or IWM below its 50-day average."""
    load_env()
    fred_key = os.getenv("FRED_API_KEY", "").strip()
    vix: float | None = None
    vix_source: str | None = None
    vix_as_of: str | None = None
    dgs10: float | None = None
    hy_spread: float | None = None
    curve_2s10s: float | None = None
    usd_idx: float | None = None
    hy_pct_1y: float | None = None
    notes: list[str] = []

    try:
        vix, vix_as_of = (vix_fetcher or fetch_vix_yahoo)()
        if vix is not None:
            vix_source = "yahoo ^VIX"
    except Exception as exc:
        notes.append(f"Yahoo ^VIX unavailable: {type(exc).__name__}")
    if fred_key:
        if vix is None:
            try:
                vix = _fetch_fred_latest("VIXCLS", fred_key)
                vix_source = "FRED VIXCLS" if vix is not None else None
            except Exception as exc:
                notes.append(f"FRED VIXCLS unavailable: {type(exc).__name__}")
        for series_id, label in (
            ("DGS10", "DGS10"),
            ("BAMLH0A0HYM2", "BAMLH0A0HYM2"),
            ("T10Y2Y", "T10Y2Y"),
            ("DTWEXBGS", "DTWEXBGS"),
        ):
            try:
                val = _fetch_fred_latest(series_id, fred_key)
                if series_id == "DGS10":
                    dgs10 = val
                elif series_id == "BAMLH0A0HYM2":
                    hy_spread = val
                elif series_id == "T10Y2Y":
                    curve_2s10s = val
                elif series_id == "DTWEXBGS":
                    usd_idx = val
                if val is not None and research_cache is not None:
                    research_cache.record_macro(series_id, as_of, val)
            except Exception as exc:
                notes.append(f"FRED {label} unavailable: {type(exc).__name__}")
        if hy_spread is not None and research_cache is not None:
            hy_pct_1y = research_cache.macro_percentile("BAMLH0A0HYM2", hy_spread, as_of).get("percentile_1y")
    else:
        notes.append("FRED_API_KEY not set; no 10-year yield or credit spreads.")
    if vix is None:
        notes.append("VIX unavailable from Yahoo and FRED; the regime uses the IWM trend only.")

    iwm_below = bool(iwm_close is not None and iwm_sma50 is not None and iwm_close < iwm_sma50)
    credit_stress = bool(hy_spread is not None and hy_spread >= 4.5)
    choppy = bool((vix is not None and vix > 25.0) or iwm_below)
    upcoming_events = get_upcoming_macro_events(as_of, horizon_days=3)
    return MacroContext(
        as_of=as_of.isoformat(),
        vix=vix,
        ten_year_yield=dgs10,
        iwm_close=iwm_close,
        iwm_sma50=iwm_sma50,
        iwm_below_sma50=iwm_below,
        choppy_regime=choppy,
        notes=notes,
        vix_source=vix_source,
        vix_as_of=vix_as_of,
        hy_credit_spread=hy_spread,
        yield_curve_2s10s=curve_2s10s,
        usd_broad_index=usd_idx,
        hy_spread_percentile_1y=hy_pct_1y,
        credit_stress=credit_stress,
        upcoming_macro_events=upcoming_events,
        market_breadth=market_breadth,
    )


# --- Finnhub earnings calendar -------------------------------------------------------------------------------------

FINNHUB = "https://finnhub.io/api/v1"
LOOKBACK_DAYS = 100  # finds the last report (quarterly reporters always have one in 100 days)
LOOKAHEAD_DAYS = 45


class _MinuteLimiter:
    """Finnhub's free tier allows 60 calls a minute: space calls at least `interval` seconds apart."""

    def __init__(self, interval: float = 1.05) -> None:
        self.interval = interval
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self.interval
        if delay > 0:
            time.sleep(delay)


_LIMITER = _MinuteLimiter()


def _finnhub(path: str, api_key: str, timeout: float = 10.0, **params: Any) -> Any:
    _LIMITER.wait()
    try:
        resp = _http_get(FINNHUB + path, params={**params, "token": api_key}, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise requests.RequestException(f"Finnhub {path} request failed ({type(exc).__name__})") from None
    return resp.json()


def finnhub_key() -> str:
    load_env()
    return os.getenv("FINNHUB_API_KEY", "").strip()


def fetch_finnhub_calendar_bulk(
    as_of: dt.date,
    window_days: int = 7,
    lookback_days: int = LOOKBACK_DAYS,
) -> dict[str, list[dict[str, Any]]] | None:
    """Every company's earnings events from as_of-lookback_days to as_of+45d, in 7-day windows.
    When `research_cache` persists historical quarters, pass `lookback_days=7` (~8 calls instead of ~21).
    {SYMBOL: [events]}; None when no key."""
    key = finnhub_key()
    if not key:
        return None
    out: dict[str, list[dict[str, Any]]] = {}
    start = as_of - dt.timedelta(days=max(0, lookback_days))
    end = as_of + dt.timedelta(days=LOOKAHEAD_DAYS)
    failed = 0
    while start <= end:
        stop = min(start + dt.timedelta(days=window_days - 1), end)
        try:
            data = _finnhub("/calendar/earnings", key, **{"from": start.isoformat(), "to": stop.isoformat()})
            for ev in (data or {}).get("earningsCalendar", []) or []:
                sym = str(ev.get("symbol", "")).upper()
                if sym:
                    out.setdefault(sym, []).append(ev)
        except Exception as exc:
            failed += 1
            print(f"warning: Finnhub calendar {start}..{stop} failed: {type(exc).__name__}", file=sys.stderr)
        start = stop + dt.timedelta(days=1)
    if failed:
        out["__FAILED_WINDOWS__"] = [{"count": failed}]
    return out


def _summarize_events(events: list[dict[str, Any]], as_of: dt.date) -> dict[str, Any]:
    dated = []
    for ev in events:
        try:
            dated.append((dt.date.fromisoformat(str(ev.get("date"))[:10]), ev))
        except ValueError:
            continue
    dated.sort(key=lambda x: x[0])
    # A report dated today counts as the next one until it has an actual EPS figure.
    upcoming = [(d, e) for d, e in dated if d > as_of or (d == as_of and e.get("epsActual") is None)]
    past = [(d, e) for d, e in dated if (d, e) not in upcoming and d <= as_of]
    out: dict[str, Any] = {}
    if upcoming:
        d, e = upcoming[0]
        out.update(next_earnings_date=d.isoformat(), next_earnings_hour=e.get("hour") or None,
                   days_to_earnings=(d - as_of).days)
    if past:
        d, e = past[-1]
        act, est = e.get("epsActual"), e.get("epsEstimate")
        surprise = None
        if act is not None and est not in (None, 0):
            surprise = round((float(act) - float(est)) / abs(float(est)) * 100.0, 2)
        out.update(last_earnings_date=d.isoformat(), last_earnings_hour=e.get("hour") or None,
                   last_eps_actual=act, last_eps_estimate=est, last_eps_surprise_pct=surprise)
    return out


def fetch_finnhub_earnings_signal(
    ticker: str,
    as_of: dt.date,
    timeout: float = 10.0,
    calendar: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Next and last earnings report for a ticker from Finnhub (the bulk `calendar` when it has the ticker, else one
    rate-limited call). Estimate revisions are filled separately (fetch_eps_revision); they start UNKNOWN here."""
    base: dict[str, Any] = {
        "days_to_earnings": None,
        "next_earnings_date": None,
        "next_earnings_hour": None,
        "earnings_date_known": False,
        "earnings_date_status": "unknown: FINNHUB_API_KEY not set",
        "earnings_date_source": None,
        "last_earnings_date": None,
        "last_earnings_hour": None,
        "last_eps_actual": None,
        "last_eps_estimate": None,
        "last_eps_surprise_pct": None,
        "eps_revision_direction": "UNKNOWN",
        "eps_revision_known": False,
        "eps_revision_source": None,
        "eps_revision_detail": "not fetched",
        "is_pead": False,
        "source": "disabled",
    }
    key = finnhub_key()
    if not key:
        return base
    base["source"] = "finnhub"
    sym = ticker.upper()
    events = (calendar or {}).get(sym)
    if events is None:
        try:
            data = _finnhub("/calendar/earnings", key, timeout=timeout, symbol=sym,
                            **{"from": (as_of - dt.timedelta(days=LOOKBACK_DAYS)).isoformat(),
                               "to": (as_of + dt.timedelta(days=LOOKAHEAD_DAYS)).isoformat()})
            events = (data or {}).get("earningsCalendar", []) or []
        except Exception as exc:
            base["earnings_date_status"] = f"unknown: Finnhub calendar call failed ({type(exc).__name__})"
            return base
    base.update(_summarize_events(events, as_of))
    if base["next_earnings_date"]:
        base.update(earnings_date_known=True, earnings_date_status="known", earnings_date_source="finnhub")
    elif base["last_earnings_date"]:
        base["earnings_date_status"] = f"none scheduled in the next {LOOKAHEAD_DAYS} days (Finnhub)"
    else:
        # Probed 2026-12-03: the free calendar returns reports from only about 30 days back (AAPL's 10-30 report and
        # PLTR's 11-03 were missing, ELF's 11-04 present), so an older last report is simply not visible.
        base["earnings_date_status"] = (f"unknown: Finnhub's calendar shows no report from about 30 days back to "
                                        f"{LOOKAHEAD_DAYS} days ahead")
    return base


def merge_yahoo_earnings_date(sig: dict[str, Any], yahoo_days_to_earnings: int | None,
                              as_of: dt.date | None = None) -> dict[str, Any]:
    """Use Yahoo's next-earnings date when Finnhub has none (Yahoo .info may be rate-limited and skipped)."""
    if not sig.get("earnings_date_known") and yahoo_days_to_earnings is not None and yahoo_days_to_earnings >= 0:
        sig.update(days_to_earnings=int(yahoo_days_to_earnings), earnings_date_known=True,
                   earnings_date_status="known", earnings_date_source="yahoo")
        if as_of is not None:
            sig["next_earnings_date"] = (as_of + dt.timedelta(days=int(yahoo_days_to_earnings))).isoformat()
    return sig


# --- Estimate revisions (Yahoo EPS trend) --------------------------------------------------------------------------

REVISION_THRESHOLD = 0.01  # a 1% move in the consensus over 30 days counts as a revision (model choice 2026-12-03)


def classify_eps_trend(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Direction of the 30-day change in consensus EPS: current quarter ("0q"), else current year ("0y").
    rows: {period: {"current": x, "30daysAgo": y}}."""
    for period in ("0q", "0y"):
        r = rows.get(period) or {}
        cur, ago = r.get("current"), r.get("30daysAgo")
        try:
            cur, ago = float(cur), float(ago)
        except (TypeError, ValueError):
            continue
        if cur != cur or ago != ago or ago == 0:  # NaN or no base
            continue
        change = (cur - ago) / abs(ago)
        direction = "UP" if change > REVISION_THRESHOLD else "DOWN" if change < -REVISION_THRESHOLD else "NEUTRAL"
        return {"eps_revision_direction": direction, "eps_revision_known": True,
                "eps_revision_source": "yahoo_eps_trend",
                "eps_revision_detail": {"period": period, "current": round(cur, 4), "30_days_ago": round(ago, 4),
                                        "change_pct": round(change * 100.0, 2)}}
    return {"eps_revision_direction": "UNKNOWN", "eps_revision_known": False, "eps_revision_source": None,
            "eps_revision_detail": "unknown: no analyst EPS trend on Yahoo"}


def fetch_eps_revision(ticker: str, session: Any = None) -> dict[str, Any]:
    """Yahoo EPS trend (consensus now vs 30 days ago). UNKNOWN with the reason when Yahoo has none or fails."""
    try:
        import yfinance as yf

        tk = yf.Ticker(ticker, session=session) if session is not None else yf.Ticker(ticker)
        df = tk.eps_trend
        if df is None or getattr(df, "empty", True):
            return classify_eps_trend({})
        return classify_eps_trend({str(idx): row.to_dict() for idx, row in df.iterrows()})
    except Exception as exc:
        return {"eps_revision_direction": "UNKNOWN", "eps_revision_known": False, "eps_revision_source": None,
                "eps_revision_detail": f"unknown: Yahoo EPS trend failed ({type(exc).__name__})"}


# --- Reaction to the last report ----------------------------------------------------------------------------------

REACTION_SESSIONS = 10  # the last report counts only if its reaction day is within the last 10 sessions
FAILED_GAP = 0.02
FAILED_DROP = -0.03
PEAD_MOVE = 0.03


def earnings_reaction(
    recent_ohlc: list[dict[str, Any]] | None,
    last_earnings_date: str | None,
    hour: str | None,
    surprise_pct: float | None,
) -> dict[str, Any]:
    """How the stock took its last report (model rule, 2026-12-03; thresholds above):
    - reaction day: the report date for a before-open ('bmo') or unknown-hour report, the next session for 'amc';
    - failed_earnings_reaction: it gapped up 2%+ and closed below the prior close, or it beat and fell 3%+;
    - is_pead (post-earnings drift, long side): it beat, rose 3%+ on the day, and still holds above the prior close.
    Only a reaction day within the last 10 completed sessions counts."""
    out = {"earnings_reaction_date": None, "earnings_reaction_return": None, "earnings_reaction_gap": None,
           "failed_earnings_reaction": False, "is_pead": False}
    if not recent_ohlc or not last_earnings_date:
        return out
    bars = recent_ohlc[-(REACTION_SESSIONS + 1):]
    idx = None
    for i, b in enumerate(bars):
        if (b["date"] > last_earnings_date) if hour == "amc" else (b["date"] >= last_earnings_date):
            idx = i
            break
    if idx is None or idx == 0:
        return out
    prior, day, last = bars[idx - 1]["close"], bars[idx], bars[-1]
    if not prior:
        return out
    ret = day["close"] / prior - 1.0
    gap = day["open"] / prior - 1.0
    beat = surprise_pct is not None and surprise_pct > 0
    out.update(
        earnings_reaction_date=day["date"],
        earnings_reaction_return=round(ret, 4),
        earnings_reaction_gap=round(gap, 4),
        failed_earnings_reaction=bool((gap >= FAILED_GAP and day["close"] < prior) or (beat and ret <= FAILED_DROP)),
        is_pead=bool(beat and ret >= PEAD_MOVE and last["close"] > prior),
    )
    return out


# --- Historical earnings backfill (Finnhub /stock/earnings + Yahoo earnings_history) & Company News ----------------

def fetch_finnhub_stock_earnings(ticker: str, limit: int = 4, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Fetch last `limit` historical quarterly EPS surprises from Finnhub `/stock/earnings` (free tier)."""
    key = finnhub_key()
    if not key:
        return []
    try:
        rows = _finnhub("/stock/earnings", key, timeout=timeout, symbol=ticker.upper(), limit=int(limit))
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        period = str(item.get("period") or "").strip()[:10]
        if len(period) != 10:
            continue
        out.append({
            "period_date": period,
            "report_date": None,
            "eps_actual": item.get("actual"),
            "eps_estimate": item.get("estimate"),
            "surprise_pct": item.get("surprisePercent"),
            "source": "finnhub_stock_earnings",
        })
    return out


def fetch_yahoo_earnings_history(ticker: str, session: Any = None) -> list[dict[str, Any]]:
    """Fetch last 4 historical quarterly EPS actual/estimate/surprise rows from Yahoo `earnings_history`."""
    try:
        import yfinance as yf

        tk = yf.Ticker(ticker, session=session) if session is not None else yf.Ticker(ticker)
        df = getattr(tk, "earnings_history", None)
        if df is None or getattr(df, "empty", True):
            return []
        out: list[dict[str, Any]] = []
        for idx, row in df.iterrows():
            period = str(idx)[:10]
            if len(period) != 10:
                continue
            sp = row.get("surprisePercent")
            surprise_pct = round(float(sp) * 100.0, 2) if sp is not None and sp == sp else None
            out.append({
                "period_date": period,
                "report_date": None,
                "eps_actual": row.get("epsActual"),
                "eps_estimate": row.get("epsEstimate"),
                "surprise_pct": surprise_pct,
                "source": "yahoo_earnings_history",
            })
        return out
    except Exception:
        return []


def enrich_earnings_with_history(
    ticker: str,
    sig: dict[str, Any],
    as_of: dt.date,
    *,
    research_cache: Any = None,
    yf_session: Any = None,
    yahoo_ok: bool = True,
) -> dict[str, Any]:
    """Persist observed earnings reports in `research_cache`, backfill missing prior quarters from Finnhub/Yahoo,
    and attach multi-quarter beat streak metrics (`beat_streak`, `beats_in_last_4`, `avg_surprise_pct_4q`)."""
    if research_cache is None:
        return sig

    seed_rows: list[dict[str, Any]] = []
    if sig.get("last_earnings_date"):
        seed_rows.append({
            "period_date": sig["last_earnings_date"],
            "report_date": sig["last_earnings_date"],
            "eps_actual": sig.get("last_eps_actual"),
            "eps_estimate": sig.get("last_eps_estimate"),
            "surprise_pct": sig.get("last_eps_surprise_pct"),
            "report_hour": sig.get("last_earnings_hour"),
            "source": sig.get("source") or "finnhub",
        })
    if sig.get("next_earnings_date"):
        seed_rows.append({
            "period_date": sig["next_earnings_date"],
            "report_date": sig["next_earnings_date"],
            "report_hour": sig.get("next_earnings_hour"),
            "source": sig.get("earnings_date_source") or sig.get("source") or "finnhub",
        })
    if seed_rows:
        research_cache.upsert_earnings(ticker, seed_rows)

    existing = research_cache.get_earnings_history(ticker, limit=6)
    scored_past = [r for r in existing if r.get("eps_actual") is not None]
    if len(scored_past) < 4:
        backfill = fetch_finnhub_stock_earnings(ticker, limit=4)
        if not backfill and yahoo_ok:
            backfill = fetch_yahoo_earnings_history(ticker, session=yf_session)
        if backfill:
            research_cache.upsert_earnings(ticker, backfill)

    summary = research_cache.summarize_earnings_persistence(ticker, as_of)
    for k in ("last_earnings_date", "last_earnings_hour", "last_eps_actual", "last_eps_estimate", "last_eps_surprise_pct"):
        if sig.get(k) is None and summary.get(k) is not None:
            sig[k] = summary[k]
    if not sig.get("earnings_date_known") and summary.get("next_earnings_date"):
        sig["next_earnings_date"] = summary["next_earnings_date"]
        sig["next_earnings_hour"] = summary.get("next_earnings_hour")
        sig["days_to_earnings"] = summary.get("days_to_earnings")
        sig["earnings_date_known"] = True
        sig["earnings_date_status"] = "known"
        sig["earnings_date_source"] = "research_cache"
    sig["quarters_tracked"] = summary.get("quarters_tracked", 0)
    sig["beat_streak"] = summary.get("beat_streak", 0)
    sig["beats_in_last_4"] = summary.get("beats_in_last_4", 0)
    sig["avg_surprise_pct_4q"] = summary.get("avg_surprise_pct_4q")
    return sig


def fetch_finnhub_company_news(
    ticker: str,
    as_of: dt.date,
    *,
    lookback_days: int = 7,
    max_items: int = 5,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch recent company news headlines via Finnhub `/company-news` (free with `FINNHUB_API_KEY`)."""
    key = finnhub_key()
    if not key:
        return []
    start = (as_of - dt.timedelta(days=max(1, lookback_days))).isoformat()
    end = as_of.isoformat()
    try:
        rows = _finnhub(
            "/company-news",
            key,
            timeout=timeout,
            symbol=ticker.upper(),
            **{"from": start, "to": end},
        )
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    seen_headlines: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        headline = str(item.get("headline") or "").strip()
        if not headline:
            continue
        norm = headline.lower()
        if norm in seen_headlines:
            continue
        seen_headlines.add(norm)
        ts = item.get("datetime")
        pub_date = None
        if isinstance(ts, (int, float)) and ts > 0:
            pub_date = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).date().isoformat()
        out.append({
            "date": pub_date or end,
            "headline": headline[:220],
            "source": str(item.get("source") or "").strip()[:60] or None,
            "url": str(item.get("url") or "").strip() or None,
        })
        if len(out) >= max_items:
            break
    return out
