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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fetch_fred_latest(series_id: str, api_key: str, timeout: float = 10.0) -> float | None:
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": 5,
    }
    resp = _http_get(url, params=params, timeout=timeout)
    resp.raise_for_status()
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
) -> MacroContext:
    """Regime: VIX (Yahoo, else FRED), 10-year yield (FRED when keyed) and IWM vs its 50-day average.
    Choppy = VIX above 25 or IWM below its 50-day average."""
    load_env()
    fred_key = os.getenv("FRED_API_KEY", "").strip()
    vix: float | None = None
    vix_source: str | None = None
    vix_as_of: str | None = None
    dgs10: float | None = None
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
        try:
            dgs10 = _fetch_fred_latest("DGS10", fred_key)
        except Exception as exc:
            notes.append(f"FRED DGS10 unavailable: {type(exc).__name__}")
    else:
        notes.append("FRED_API_KEY not set; no 10-year yield.")
    if vix is None:
        notes.append("VIX unavailable from Yahoo and FRED; the regime uses the IWM trend only.")

    iwm_below = bool(iwm_close is not None and iwm_sma50 is not None and iwm_close < iwm_sma50)
    choppy = bool((vix is not None and vix > 25.0) or iwm_below)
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
    resp = _http_get(FINNHUB + path, params={**params, "token": api_key}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def finnhub_key() -> str:
    load_env()
    return os.getenv("FINNHUB_API_KEY", "").strip()


def fetch_finnhub_calendar_bulk(as_of: dt.date, window_days: int = 7) -> dict[str, list[dict[str, Any]]] | None:
    """Every company's earnings events from as_of-100d to as_of+45d, in 7-day windows (about 21 calls a run instead
    of one per ticker). {SYMBOL: [events]}; None when no key. A failed window is skipped (its tickers fall back to a
    per-ticker call)."""
    key = finnhub_key()
    if not key:
        return None
    out: dict[str, list[dict[str, Any]]] = {}
    start = as_of - dt.timedelta(days=LOOKBACK_DAYS)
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
