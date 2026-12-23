"""FINRA Reg SHO Daily Short Sale Volume & SEC Fails-to-Deliver (FTD) parsers."""

from __future__ import annotations

import datetime as dt
import io
import sys
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from src.config import get_sec_user_agent

FINRA_REGSHO_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{yyyymmdd}.txt"
# SEC fails-to-deliver files, published twice a month: "a" = days 1-15, "b" = day 16 to month end.
SEC_FTD_URL = "https://www.sec.gov/files/data/fails-deliver-data/cnsfails{yyyymm}{half}.zip"


@dataclass
class FinraShortRecord:
    date: str
    symbol: str
    short_volume: int
    short_exempt_volume: int
    total_volume: int
    short_vol_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FtdRecord:
    settlement_date: str
    cusip: str
    symbol: str
    quantity_fails: int
    price: float
    notional_usd: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_finra_regsho_text(text: str) -> dict[str, FinraShortRecord]:
    """Parse FINRA CNMSshvolYYYYMMDD.txt pipe-delimited content into a symbol map."""
    records: dict[str, FinraShortRecord] = {}
    data_rows = bad_rows = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("Date|"):
            continue
        parts = line.split("|")
        if len(parts) == 1 and line.isdigit():  # the file's trailer: its row count
            continue
        data_rows += 1
        if len(parts) < 5:  # counted, so a delimiter change warns
            bad_rows += 1
            continue
        date_str, symbol = parts[0].strip(), parts[1].strip().upper()
        try:
            # FINRA's file carries fractional share volumes ("306513.965665"); int() alone rejected ~97% of rows.
            short_raw = float(parts[2].strip())
            exempt_vol = int(round(float(parts[3].strip())))
            total_raw = float(parts[4].strip())
        except ValueError:
            bad_rows += 1
            continue
        if total_raw <= 0:
            continue
        short_vol, total_vol = int(round(short_raw)), int(round(total_raw))
        ratio = short_raw / total_raw
        records[symbol] = FinraShortRecord(
            date=date_str,
            symbol=symbol,
            short_volume=short_vol,
            short_exempt_volume=exempt_vol,
            total_volume=total_vol,
            short_vol_ratio=round(ratio, 4),
        )
    if data_rows and bad_rows / data_rows > 0.10:  # a format change must be loud, never a silent near-empty map
        print(f"warning: FINRA short-volume file: {bad_rows} of {data_rows} rows did not parse", file=sys.stderr)
    return records


def parse_sec_ftd_text(text: str) -> dict[str, list[FtdRecord]]:
    """Parse biweekly SEC Fails-to-Deliver pipe-delimited text grouped by symbol."""
    by_symbol: dict[str, list[FtdRecord]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.upper().startswith("SETTLEMENT DATE|"):
            continue
        parts = line.split("|")
        if len(parts) < 6:
            continue
        sdate = parts[0].strip()
        cusip = parts[1].strip()
        symbol = parts[2].strip().upper()
        try:
            qty = int(round(float(parts[3].strip())))
        except ValueError:
            continue
        try:  # a row whose price does not parse keeps its quantity (the spike rule reads only the quantity)
            price = float(parts[5].strip() or 0.0)
        except ValueError:
            price = 0.0
        rec = FtdRecord(
            settlement_date=sdate,
            cusip=cusip,
            symbol=symbol,
            quantity_fails=qty,
            price=price,
            notional_usd=round(qty * price, 2),
        )
        by_symbol.setdefault(symbol, []).append(rec)
    return by_symbol


def ftd_recent_dates(ftd_map: dict[str, list[FtdRecord]], n: int = 5) -> list[str]:
    """The `n` newest settlement dates in the loaded fails-to-deliver data, newest first (YYYYMMDD strings)."""
    dates = {r.settlement_date for recs in ftd_map.values() for r in recs}
    return sorted(dates, reverse=True)[:n]


FTD_MAX_AGE_DAYS = 60


def _ftd_date(s: str) -> dt.date | None:
    try:
        return dt.datetime.strptime(str(s)[:8], "%Y%m%d").date()
    except ValueError:
        return None


def summarize_short_trends(
    daily_maps: list[dict[str, FinraShortRecord]],
    symbol: str,
    ftd_records: list[FtdRecord] | None = None,
    float_shares: float | None = None,
    ftd_dates: list[str] | None = None,
    as_of: dt.date | None = None,
) -> dict[str, Any]:
    """Compute latest short-vol ratio, 5d vs 20d short-vol trend, and FTD spike flag.

    `daily_maps` should be ordered newest-first (index 0 = most recent trading day).
    `ftd_dates` (the newest settlement dates in the whole FTD file, from `ftd_recent_dates`) and `as_of` keep old
    fails out of the spike: a symbol's newest fail counts only when it is on one of those dates (a symbol missing
    from the newest dates has no fails outstanding), and data ending more than FTD_MAX_AGE_DAYS before `as_of`
    never sets the spike.
    """
    sym = symbol.upper()
    ratios = [m[sym].short_vol_ratio for m in daily_maps if sym in m]
    latest_ratio = ratios[0] if ratios else None
    avg_5d = sum(ratios[:5]) / len(ratios[:5]) if ratios[:5] else None
    avg_20d = sum(ratios[:20]) / len(ratios[:20]) if ratios[:20] else None
    rising_short_trend = bool(avg_5d is not None and avg_20d is not None and avg_5d > avg_20d)

    latest_ftd_qty = 0
    ftd_spike = False
    ftd_latest_date: str | None = None
    newest_overall = ftd_dates[0] if ftd_dates else None
    ftd_status = "ok" if (ftd_records or ftd_dates) else "no fails-to-deliver data loaded"
    too_old = False
    if newest_overall and as_of is not None:
        nd = _ftd_date(newest_overall)
        if nd is not None and (as_of - nd).days > FTD_MAX_AGE_DAYS:
            too_old = True
            ftd_status = f"fails-to-deliver data too old (ends {nd.isoformat()})"
    if ftd_records:
        ordered = sorted(ftd_records, key=lambda r: r.settlement_date)
        ftd_latest_date = ordered[-1].settlement_date
        current = not ftd_dates or ftd_latest_date in ftd_dates
        latest_ftd_qty = ordered[-1].quantity_fails if current else 0
        mean_qty = sum(r.quantity_fails for r in ordered) / len(ordered)
        pct_float = (latest_ftd_qty / float_shares) if float_shares and float_shares > 0 else 0.0
        ftd_spike = bool(
            not too_old and latest_ftd_qty > 0
            and ((latest_ftd_qty >= 50_000 and latest_ftd_qty >= 2.0 * max(mean_qty, 1.0)) or pct_float >= 0.005)
        )

    return {
        "latest_short_vol_ratio": round(latest_ratio, 4) if latest_ratio is not None else None,
        "short_vol_ratio_5d": round(avg_5d, 4) if avg_5d is not None else None,
        "short_vol_ratio_20d": round(avg_20d, 4) if avg_20d is not None else None,
        "rising_short_trend": rising_short_trend,
        "latest_ftd_shares": latest_ftd_qty,
        "ftd_spike": ftd_spike,
        "ftd_latest_date": ftd_latest_date,
        "ftd_as_of": newest_overall,
        "ftd_status": ftd_status,
        "short_or_ftd_spike": bool((latest_ratio is not None and latest_ratio >= 0.55) or ftd_spike),
    }


def fetch_recent_finra_regsho(
    as_of: dt.date,
    lookback_trading_days: int = 20,
    timeout: float = 15.0,
    report: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> list[dict[str, FinraShortRecord]]:
    """Fetch up to `lookback_trading_days` of FINRA Reg SHO daily files (newest first).

    When `cache_dir` is provided, each published daily file is saved once (published daily
    short-sale files never change), reducing daily downloads from 20 files to 1 new file.

    Failures are counted, never swallowed (fork Part B bug 5): `report` (when given) gets `finra_days_loaded`,
    `finra_days_missing` (no file: a holiday or not yet published), `finra_days_failed` (network error, server
    error or an unreadable file) and up to 3 `finra_errors`; a warning is printed when any day failed or none loaded.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": get_sec_user_agent(warn=False)})

    daily_maps: list[dict[str, FinraShortRecord]] = []
    cursor = as_of
    attempts = 0
    max_calendar_days = lookback_trading_days * 2 + 10
    missing = failed = 0
    errors: list[str] = []

    while len(daily_maps) < lookback_trading_days and attempts < max_calendar_days:
        attempts += 1
        if cursor.weekday() < 5:
            ymd = cursor.strftime("%Y%m%d")
            saved = Path(cache_dir) / f"CNMSshvol{ymd}.txt" if cache_dir else None
            if saved is not None and saved.exists():
                try:
                    parsed = parse_finra_regsho_text(saved.read_text(encoding="utf-8", errors="ignore"))
                    if parsed:
                        daily_maps.append(parsed)
                        cursor -= dt.timedelta(days=1)
                        continue
                except OSError:
                    pass
            url = FINRA_REGSHO_URL.format(yyyymmdd=ymd)
            try:
                resp = session.get(url, timeout=timeout)
                if resp.status_code == 200 and "Date|Symbol|" in resp.text:
                    parsed = parse_finra_regsho_text(resp.text)
                    if parsed:
                        if saved is not None:
                            try:
                                saved.parent.mkdir(parents=True, exist_ok=True)
                                tmp = saved.with_suffix(".txt.tmp")
                                tmp.write_text(resp.text, encoding="utf-8")
                                tmp.replace(saved)
                            except OSError:
                                pass
                        daily_maps.append(parsed)
                    else:
                        failed += 1
                        errors.append(f"{cursor}: file had no rows")
                elif resp.status_code in (403, 404):
                    missing += 1  # FINRA answers 403/404 for a day with no file (holiday, not yet published)
                else:
                    failed += 1
                    errors.append(f"{cursor}: HTTP {resp.status_code}")
            except Exception as exc:
                failed += 1
                errors.append(f"{cursor}: {type(exc).__name__}")
        cursor -= dt.timedelta(days=1)

    if report is not None:
        report.update({"finra_days_loaded": len(daily_maps), "finra_days_missing": missing,
                       "finra_days_failed": failed, "finra_errors": errors[:3]})
    if failed or not daily_maps:
        print(f"warning: FINRA short volume: {len(daily_maps)} days loaded, {failed} failed, {missing} missing"
              + (f" ({'; '.join(errors[:3])})" if errors else ""), file=sys.stderr)
    return daily_maps


def _ftd_periods(as_of: dt.date, count: int) -> list[tuple[str, str]]:
    """The `count` most recent half-month periods that could be published by `as_of`, newest first. The SEC posts a
    half-month file roughly two weeks after it ends, so the search starts one half-month back."""
    y, m, half = as_of.year, as_of.month, "b" if as_of.day > 15 else "a"
    out: list[tuple[str, str]] = []
    for _ in range(count + 2):  # +2: today's period and the one before are usually not out yet
        out.append((f"{y:04d}{m:02d}", half))
        if half == "b":
            half = "a"
        else:
            half = "b"
            m -= 1
            if m == 0:
                y, m = y - 1, 12
    return out[1:]


def fetch_recent_sec_ftd(
    as_of: dt.date,
    periods: int = 2,
    timeout: float = 30.0,
    report: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, list[FtdRecord]]:
    """Download the newest `periods` SEC fails-to-deliver files and merge them by symbol (fork Part B bug 2: the
    parser had no caller, so `ftd_spike` was always False and the bucket 2 squeeze long could never fire).

    A published half-month file never changes, so with `cache_dir` each good zip is saved once
    (`cnsfails<yyyymm><half>.zip`) and read from disk on later runs."""
    session = requests.Session()
    session.headers.update({"User-Agent": get_sec_user_agent(warn=False)})
    merged: dict[str, list[FtdRecord]] = {}
    loaded: list[str] = []
    from_disk: list[str] = []
    errors: list[str] = []
    for yyyymm, half in _ftd_periods(as_of, periods):
        if len(loaded) >= periods:
            break
        key = f"{yyyymm}{half}"
        url = SEC_FTD_URL.format(yyyymm=yyyymm, half=half)
        saved = Path(cache_dir) / f"cnsfails{key}.zip" if cache_dir else None
        try:
            content: bytes | None = None
            if saved is not None and saved.exists():
                try:
                    content = saved.read_bytes()
                    zipfile.ZipFile(io.BytesIO(content)).testzip()
                    from_disk.append(key)
                except (OSError, zipfile.BadZipFile):
                    content = None  # a damaged copy is downloaded again
            if content is None:
                resp = session.get(url, timeout=timeout)
                if resp.status_code == 404:
                    continue  # not published yet
                if resp.status_code != 200:
                    errors.append(f"{key}: HTTP {resp.status_code}")
                    continue
                content = resp.content
                zipfile.ZipFile(io.BytesIO(content)).testzip()  # a bad body raises before it is saved
                if saved is not None:
                    try:
                        saved.parent.mkdir(parents=True, exist_ok=True)
                        tmp = saved.with_suffix(".zip.tmp")
                        tmp.write_bytes(content)
                        tmp.replace(saved)
                    except OSError as exc:
                        errors.append(f"{key}: not saved ({type(exc).__name__})")
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                text = zf.read(zf.namelist()[0]).decode("latin-1", errors="replace")
            for sym, recs in parse_sec_ftd_text(text).items():
                merged.setdefault(sym, []).extend(recs)
            loaded.append(key)
        except Exception as exc:
            errors.append(f"{key}: {type(exc).__name__}")
    newest = ftd_recent_dates(merged, 1)
    if report is not None:
        report.update({"ftd_periods_loaded": loaded, "ftd_periods_from_disk": from_disk, "ftd_errors": errors[:3],
                       "ftd_symbols": len(merged), "ftd_newest_date": newest[0] if newest else None})
    if not loaded:
        print("warning: SEC fails-to-deliver: no file loaded" + (f" ({'; '.join(errors[:3])})" if errors else ""),
              file=sys.stderr)
    return merged
