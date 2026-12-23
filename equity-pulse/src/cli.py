"""Equity Pulse CLI: ingest, grade-ledger, screen, validate-report, record-ledger, notify."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from time import time as _wall_time  # Unix time, for the driver's stage deadline (tests replace `time` with a clock)
from typing import Any

import yaml

from src.config import (
    CONFIG_PATH,
    DATA_DIR,
    REPORTS_DIR,
    MissingSecUserAgent,
    load_env,
    load_universe_config,
    require_sec_user_agent,
)
from src.ingest.finra_ats import fetch_recent_finra_ats, summarize_ats_footprint
from src.ingest.finra_short import (
    FTD_MAX_AGE_DAYS,
    _ftd_date,
    fetch_recent_finra_regsho,
    fetch_recent_sec_ftd,
    ftd_recent_dates,
    summarize_short_trends,
)
from src.ingest.macro_earnings import (
    earnings_reaction,
    enrich_earnings_with_history,
    fetch_eps_revision,
    fetch_finnhub_calendar_bulk,
    fetch_finnhub_company_news,
    fetch_finnhub_earnings_signal,
    fetch_macro_context,
    merge_yahoo_earnings_date,
)
from src.ingest.market_data import (
    MarketCacheStore,
    _build_yf_session,
    compute_market_breadth,
    enrich_snapshot_metadata,
    fetch_batch_market_snapshots,
    fetch_bulk_ohlcv_snapshots,
)
from src.ingest.research_cache import ResearchCache
from src.ingest.options_flow import OptionsFlowSummary, fetch_options_flow, options_unavailable_text
from src.ingest.sec_edgar import SecEdgarClient, sign_events_by_reaction
from src.ingest.universe import fetch_us_equity_universe, select_fundamental_prescreen, select_pass2_candidates
from src.ledger.store import SignalLedger, _closed_phrase
from src.notify.push import send_covered_call_alerts, send_notifications
from src.render_html import write_report_dashboard
from src.setup_stamp import compute_setup_hash, record_setup_if_new
from src.screener.bucket_breakouts import score_bucket_1
from src.screener.bucket_etfs import passes_etf_filter, score_bucket_4
from src.screener.bucket_fundamentals import score_bucket_3
from src.screener.bucket_swings import score_bucket_2
from src.screener.filters import passes_cooldown_filter, passes_universe_filter
from src.tls import configure_system_tls
from src.validate import validate_report


FORM4_PARSE_CAP = 20  # newest Form 4 filings (last 14 days) parsed per ticker; was 6. SEC pacing: sec_edgar.py limiter
FUNDAMENTAL_PRESCREEN_SLOTS = 40  # defaults; universe.yaml full_scan overrides
PASS2_TIME_BUDGET_SEC = 15 * 60
PASS2_MIN_ENRICH = 120  # floor the time budget never cuts below
# Pass 2 stops (floor or not) only when the next name plus the work after enrichment would run ingest past its stage
# limit (Sol re-audit 2026-12-03). The next name is expected to take the running mean of the names so far (this prior
# before the first: about the re-audit's 31 min / 120 names). The work after enrichment (the macro step and, in cold
# start, the screen, which shares that limit: run_daily.py INGEST_TIMEOUT, screen_budget) is the slowest of the last
# 10 measured runs, else POST_ENRICH_DEFAULT_SEC: 3 min, not measured yet, chosen as conservative (the screen scores
# cached records locally; the macro step is one benchmark read).
PASS2_TICKER_PRIOR_SEC = 15.0
POST_ENRICH_DEFAULT_SEC = 180.0
# Used when ingest runs without the driver (no EP_INGEST_STAGE_DEADLINE): run_daily.py INGEST_TIMEOUT.
INGEST_STAGE_LIMIT_SEC = 35 * 60


def _full_scan_setting(key: str, default: float) -> Any:
    """A full_scan setting from universe.yaml (read here so config.py stays the grading worker's file)."""
    try:
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        val = (raw.get("full_scan") or {}).get(key)
        return type(default)(val) if val is not None else default
    except Exception:
        return default


def _parse_date(date_str: str | None) -> dt.date:
    return dt.date.fromisoformat(date_str) if date_str else dt.date.today()


def _fetch_yf_history_bars(ticker: str, start_date_iso: str) -> list[dict[str, Any]]:
    import yfinance as yf

    # OHLC as traded (yfinance adjusts it for splits only), plus the dividend-adjusted close for total return and
    # the split ratios, which the grader uses to rescale a pick's levels (src/ledger/store.py bar contract).
    df = yf.download(ticker, start=start_date_iso, interval="1d", auto_adjust=False, actions=True, progress=False)
    return _bars_from_download(df)


def _bars_from_download(df: Any, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """yfinance daily frame -> bar dicts. During the session today's unfinished bar is dropped, so a 10:30 or 13:30
    retry run never grades (or closes) a pick, or its IWM / SPY leg, on a mid-day price."""
    from src.ingest.market_data import drop_in_progress_bar

    if df is None or df.empty:
        return []
    df, _ = drop_in_progress_bar(df, now)
    if df is None or df.empty:
        return []

    def _val(row: Any, col: str) -> float | None:
        if col not in row.index.get_level_values(0):
            return None
        v = row[col]
        v = v.iloc[0] if hasattr(v, "iloc") else v
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if f != f else f  # NaN -> None

    bars: list[dict[str, Any]] = []
    for idx, row in df.iterrows():
        d_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
        bar: dict[str, Any] = {
            "date": d_str,
            "open": _val(row, "Open"),
            "high": _val(row, "High"),
            "low": _val(row, "Low"),
            "close": _val(row, "Close"),
            "adj_close": _val(row, "Adj Close"),
            "volume": _val(row, "Volume"),
        }
        if None in (bar["open"], bar["high"], bar["low"], bar["close"]):
            continue
        split = _val(row, "Stock Splits")
        if split:
            bar["split"] = split
        bars.append(bar)
    return bars


def cmd_grade_ledger(args: argparse.Namespace) -> int:
    as_of = _parse_date(args.date)
    ledger = SignalLedger()
    count = ledger.grade_all(_fetch_yf_history_bars, as_of=as_of)
    scorecard = ledger.get_scorecard(as_of=as_of)
    prev_day = ledger.get_previous_day_accuracy(as_of=as_of)
    print(
        json.dumps(
            {
                "graded_signals": count,
                "previous_day_accuracy": prev_day,
                "scorecard": scorecard,
            },
            indent=2,
        )
    )
    return 0


def _stage_seconds_left() -> float:
    """Seconds until the driver kills the ingest stage (EP_INGEST_STAGE_DEADLINE, a Unix time it sets from its own
    stage timeout and the run deadline); INGEST_STAGE_LIMIT_SEC when ingest runs on its own."""
    raw = os.environ.get("EP_INGEST_STAGE_DEADLINE")
    try:
        return float(raw) - _wall_time() if raw else float(INGEST_STAGE_LIMIT_SEC)
    except ValueError:
        return float(INGEST_STAGE_LIMIT_SEC)


def _post_enrich_estimate(runs_path: Path | None = None) -> float:
    """Seconds the work after enrichment needs: the slowest of the last 10 runs.jsonl lines that measured it (the
    screen stage plus ingest's macro step, `pass2_post_seconds`), else POST_ENRICH_DEFAULT_SEC."""
    path = runs_path or (DATA_DIR / "runs.jsonl")
    seen: list[float] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            screen = (r.get("stage_seconds") or {}).get("screen") if isinstance(r, dict) else None
            if isinstance(screen, (int, float)):
                seen.append(float(screen) + float(r.get("pass2_post_seconds") or 0.0))
    except OSError:
        pass
    return max(seen[-10:]) if seen else POST_ENRICH_DEFAULT_SEC


def cmd_ingest(args: argparse.Namespace) -> int:
    stage_end = time.monotonic() + _stage_seconds_left()
    load_env()
    # A lost .env must stop the run with one clear line, not a day of SEC 403s under a placeholder contact.
    try:
        require_sec_user_agent()
    except MissingSecUserAgent as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    as_of = _parse_date(args.date)
    cfg = load_universe_config()
    cache = MarketCacheStore()
    data_root = Path(cache.db_path).parent
    research_cache = ResearchCache(data_root / "research_cache.db")
    from src.ingest.catalyst_intel import CatalystIntelStore, get_or_fetch_eps_revision
    from src.ingest.ohlcv_store import (
        OhlcvBarStore,
        compute_earnings_move_stats,
        fetch_incremental_ohlcv_snapshots,
    )

    catalyst_store = CatalystIntelStore(data_root / "catalyst_intel.db")
    ohlcv_store = OhlcvBarStore(data_root / "ohlcv_bars.db")
    sec_client = SecEdgarClient()
    sec_client.cik_cache_path = data_root / "sec_ticker_map.json"  # saved copy, used when the SEC list download fails
    sec_client.frames_cache_dir = data_root / "sec_frames"
    sec_client.research_cache = research_cache
    sec_client.catalyst_store = catalyst_store

    # Cache retention (fork Part B bug 6): run dates older than cache_keep_days are deleted before today's ingest.
    keep_days = int(_full_scan_setting("cache_keep_days", 45))
    pruned = cache.prune(keep_days, today=as_of) if keep_days > 0 else 0

    feeds: dict[str, Any] = {"cache_rows_pruned": pruned}
    finra_days = 5 if args.smoke else 20
    finra_maps = fetch_recent_finra_regsho(
        as_of,
        lookback_trading_days=finra_days,
        report=feeds,
        cache_dir=data_root / "finra_regsho",
    )
    # SEC fails-to-deliver (fork Part B bug 2): feeds ftd_spike, which the bucket 2 squeeze long requires
    ftd_map = fetch_recent_sec_ftd(as_of, periods=1 if args.smoke else 2, report=feeds,
                                   cache_dir=DATA_DIR / "sec_ftd")
    ftd_dates = ftd_recent_dates(ftd_map, 5)
    newest_ftd = _ftd_date(ftd_dates[0]) if ftd_dates else None
    if newest_ftd is not None and (as_of - newest_ftd).days > FTD_MAX_AGE_DAYS:
        feeds["ftd_status"] = f"fails-to-deliver data too old (ends {newest_ftd.isoformat()})"
    else:
        feeds["ftd_status"] = "ok" if ftd_dates else "no fails-to-deliver data loaded"
    pass1_ftd = ftd_map if feeds["ftd_status"] == "ok" else None
    ats_map = (
        {}
        if getattr(args, "skip_ats", False)
        else fetch_recent_finra_ats(as_of, weeks=2 if args.smoke else 5, report=feeds,
                                    cache_dir=DATA_DIR / "finra_ats")
    )

    mode = "smoke" if args.smoke else ("custom" if args.tickers else "full_us_twopass")
    total_directory_size = 0
    universe_size = 0
    pass1_downloaded = 0
    pass2_selected: list[dict[str, Any]] = []
    fundamental_prescreen_count = 0

    yf_session = _build_yf_session()
    etf_only = bool(getattr(args, "etf_only", False))
    if etf_only:
        mode = "etf_only"
        snapshots = fetch_batch_market_snapshots(["SPY", "IWM"])
        target_tickers = []
    elif args.tickers or args.smoke:
        tickers = (
            [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
            if args.tickers
            else list(cfg.smoke_tickers)
        )
        if not tickers:
            print("No tickers specified for ingestion.", file=sys.stderr)
            return 1
        universe_size = len(tickers)
        fetch_list = list(dict.fromkeys(tickers + ["SPY", "IWM"]))
        snapshots = fetch_batch_market_snapshots(fetch_list)
        pass1_downloaded = len([t for t in tickers if t in snapshots])
        target_tickers = [t for t in tickers if t in snapshots]
    else:
        # Full US Market Two-Pass Scanner:
        # Pass 1: Discover all NYSE/NASDAQ/NYSE American SEC-reporting common equities & bulk OHLCV
        cik_map = sec_client.get_ticker_cik_map()
        universe_meta = fetch_us_equity_universe(cik_map, cfg)
        all_symbols = list(universe_meta.keys())
        total_directory_size = len(all_symbols)
        if args.max_universe and args.max_universe > 0:
            all_symbols = all_symbols[: args.max_universe]
        universe_size = len(all_symbols)

        exch_map = {sym: universe_meta[sym]["exchange"] for sym in all_symbols}
        print(
            f"[Pass 1] Discovered {total_directory_size} US SEC-reporting common equities; "
            f"downloading bulk OHLCV for {universe_size} (chunks of {cfg.ohlcv_chunk_size})...",
            file=sys.stderr,
        )
        if getattr(args, "no_ohlcv_cache", False):
            snapshots = fetch_bulk_ohlcv_snapshots(
                ["SPY", "IWM"] + all_symbols,
                exchange_map=exch_map,
                chunk_size=cfg.ohlcv_chunk_size,
                use_stooq_fallback=False,
            )
        else:
            snapshots, ohlcv_stats = fetch_incremental_ohlcv_snapshots(
                ["SPY", "IWM"] + all_symbols,
                ohlcv_store,
                exchange_map=exch_map,
                chunk_size=cfg.ohlcv_chunk_size,
                as_of=as_of,
            )
            feeds["ohlcv_incremental"] = ohlcv_stats
            ohlcv_store.prune_old_bars(keep_days=450, today=as_of)
        pass1_downloaded = len([s for s in all_symbols if s in snapshots])

        max_enrich = args.max_enrich if args.max_enrich and args.max_enrich > 0 else cfg.max_pass2_enrich
        fund_slots = min(_full_scan_setting("fundamental_prescreen_slots", FUNDAMENTAL_PRESCREEN_SLOTS), max_enrich)
        equity_snaps = {s: snapshots[s] for s in all_symbols if s in snapshots}
        pass2_selected = select_pass2_candidates(equity_snaps, finra_maps, cfg, max_enrich=max_enrich - fund_slots,
                                                 ftd=pass1_ftd, ftd_dates=ftd_dates)
        # Fundamentals-first path: fast-growing companies with no price trigger (review item 15)
        growth_by_cik = sec_client.fetch_revenue_growth_frames(as_of) if fund_slots > 0 else {}
        growth_by_ticker = {sym: growth_by_cik[cik] for sym, cik in cik_map.items() if cik in growth_by_cik}
        fund_selected = select_fundamental_prescreen(
            equity_snaps, growth_by_ticker, cfg, slots=fund_slots,
            exclude={item["ticker"] for item in pass2_selected},
        )
        # Unused fundamentals slots go back to the price-trigger path
        if len(fund_selected) < fund_slots:
            pass2_selected = select_pass2_candidates(
                equity_snaps, finra_maps, cfg, max_enrich=max_enrich - len(fund_selected),
                ftd=pass1_ftd, ftd_dates=ftd_dates)
            chosen = {item["ticker"] for item in pass2_selected}
            fund_selected = [f for f in fund_selected if f["ticker"] not in chosen]
        fundamental_prescreen_count = len(fund_selected)
        pass2_selected = sorted(pass2_selected + fund_selected, key=lambda x: x["pass1_score"], reverse=True)
        target_tickers = [item["ticker"] for item in pass2_selected]
        print(
            f"[Pass 2] Enriching {len(target_tickers)} qualifiers ({fundamental_prescreen_count} from the "
            f"fundamentals-first path) from {pass1_downloaded} OHLCV snapshots via yfinance metadata, options chains, "
            f"Finnhub & SEC EDGAR...",
            file=sys.stderr,
        )

    # One loop per ticker, highest Pass-1 score first, under a time budget: a slow day drops the lowest-ranked
    # tickers whole instead of running the ingest stage into its timeout (run_daily.py INGEST_TIMEOUT, 35 min).
    budget_sec = float(getattr(args, "pass2_budget_sec", 0) or _full_scan_setting("pass2_time_budget_sec", PASS2_TIME_BUDGET_SEC))
    pass2_started = time.monotonic()
    try:
        calendar = fetch_finnhub_calendar_bulk(as_of, lookback_days=7)
    except TypeError:
        calendar = fetch_finnhub_calendar_bulk(as_of)
    full_mode = not (args.tickers or args.smoke)
    consecutive_info_misses = 0
    yahoo_ok = True
    cut_by_budget = 0
    floor_shortfall = 0
    ingested = 0
    options_loaded = 0
    skip_options = bool(getattr(args, "skip_options", False))
    post_need = _post_enrich_estimate()
    loop_started = time.monotonic()
    worked = 0
    sec_ok = sec_failed = 0
    for pos, sym in enumerate(target_tickers):
        snap = snapshots.get(sym)
        if snap is None:
            continue
        # The time budget never cuts below PASS2_MIN_ENRICH tickers (the enrich count before 2026-12-03); time past the
        # budget for that floor comes out of ingest's own stage limit. The only stop below the floor: enriching this
        # name (the running mean so far) plus the work after enrichment would pass that limit, and the stage would
        # be killed with no brief at all. What was enriched is kept; a shortfall goes on the run line.
        now = time.monotonic()
        elapsed = now - pass2_started
        per_name = (now - loop_started) / worked if worked else PASS2_TICKER_PRIOR_SEC
        if now + per_name + post_need > stage_end:
            floor_shortfall = max(min(PASS2_MIN_ENRICH, len(target_tickers)) - pos, 0)
            cut_by_budget = len(target_tickers) - pos
            print(f"[Pass 2] the next name would run ingest past its stage limit at {elapsed:.0f}s: stopped with "
                  f"{cut_by_budget} not enriched ({floor_shortfall} short of the {PASS2_MIN_ENRICH}-ticker floor)",
                  file=sys.stderr)
            break
        worked += 1
        if pos >= PASS2_MIN_ENRICH and elapsed > budget_sec:
            cut_by_budget = len(target_tickers) - pos
            print(f"[Pass 2] time budget {budget_sec:.0f}s used: {cut_by_budget} lowest-ranked tickers not enriched",
                  file=sys.stderr)
            break
        if full_mode and yahoo_ok:
            enrich_snapshot_metadata(snap, yf_session=yf_session, research_cache=research_cache, as_of=as_of)
            if snap.market_cap is None:
                consecutive_info_misses += 1
                # Yahoo .info is rate-limited: stop calling it; SEC XBRL backfills market cap and EV, Finnhub dates
                yahoo_ok = consecutive_info_misses < 5
            else:
                consecutive_info_misses = 0
        public_float_usd = (snap.float_shares * snap.close) if (snap.float_shares and snap.close) else None
        sec_profile = sec_client.fetch_ticker_sec_profile(
            ticker=sym,
            as_of=as_of,
            market_cap=snap.market_cap,
            ref_price=snap.close,
            public_float_usd=public_float_usd,
            dilution_lookback_days=cfg.dilution_lookback_days,
            max_form4_xmls=3 if args.smoke else FORM4_PARSE_CAP,
        )
        status = str(sec_profile.get("sec_status") or "")
        if status == "ok":
            sec_ok += 1
        elif status != "no SEC CIK for this ticker":  # a ticker with no SEC filer is not an SEC failure
            sec_failed += 1
        # 8-K 2.02 / 8.01 have no sign of their own: sign them by the stock's move after the filing (fork Part B bug 3)
        sign_events_by_reaction(sec_profile.get("eight_k_events") or [], snap.recent_ohlc)
        # Backfill market_cap / enterprise_value from SEC XBRL if Yahoo .info was rate-limited
        sec_fund = sec_profile.get("fundamentals", {})
        if snap.market_cap is None and sec_fund.get("derived_market_cap"):
            snap.market_cap = float(sec_fund["derived_market_cap"])
        if snap.enterprise_value is None and sec_fund.get("derived_enterprise_value"):
            snap.enterprise_value = float(sec_fund["derived_enterprise_value"])
        if snap.float_shares is None and sec_fund.get("shares_outstanding"):
            # Shares outstanding overstates the float (insider and locked-up shares): marked so the squeeze and
            # baby-shelf readings can say the float is an estimate.
            snap.float_shares = float(sec_fund["shares_outstanding"])
            snap.float_estimated = True
        short_summary = summarize_short_trends(finra_maps, sym, ftd_records=ftd_map.get(sym),
                                               float_shares=snap.float_shares, ftd_dates=ftd_dates, as_of=as_of)
        est_adv = (
            snap.avg_dollar_vol_20d / snap.close
            if (snap.avg_dollar_vol_20d and snap.close and snap.close > 0)
            else None
        )
        ats_summary = summarize_ats_footprint(ats_map.get(sym), avg_daily_vol_20d=est_adv)
        earnings_sig = merge_yahoo_earnings_date(
            fetch_finnhub_earnings_signal(sym, as_of, calendar=calendar), snap.days_to_earnings, as_of)
        earnings_sig = enrich_earnings_with_history(
            sym,
            earnings_sig,
            as_of,
            research_cache=research_cache,
            yf_session=yf_session,
            yahoo_ok=bool(yahoo_ok and yf_session is not None),
        )
        if yahoo_ok:
            earnings_sig.update(
                get_or_fetch_eps_revision(
                    sym,
                    as_of,
                    catalyst_store,
                    fetcher=lambda s: fetch_eps_revision(s, session=yf_session),
                )
            )
        else:
            cached_rev = catalyst_store.get_fresh_eps_revision(sym, as_of, max_age_days=7)
            if cached_rev is not None:
                earnings_sig.update(cached_rev)
            else:
                earnings_sig["eps_revision_detail"] = "unknown: Yahoo was rate-limiting this run, so it was not asked"
        stored_erows = research_cache.get_earnings_history(sym, limit=8)
        if stored_erows:
            move_stats = compute_earnings_move_stats(ohlcv_store, sym, stored_erows)
            if move_stats.get("events_measured"):
                earnings_sig["historical_earnings_moves"] = move_stats
        reaction = earnings_reaction(snap.recent_ohlc, earnings_sig.get("last_earnings_date"),
                                     earnings_sig.get("last_earnings_hour"), earnings_sig.get("last_eps_surprise_pct"))
        snap.failed_earnings_reaction = bool(snap.failed_earnings_reaction or reaction.pop("failed_earnings_reaction"))
        earnings_sig.update(reaction)
        earnings_sig["failed_earnings_reaction"] = snap.failed_earnings_reaction
        options_sig = (
            OptionsFlowSummary(source="skipped").to_dict()
            if skip_options
            else fetch_options_flow(sym, snap.close, as_of, yf_session=yf_session, max_expirations=2)
        )
        if options_sig.get("has_options"):
            options_loaded += 1
            atm_iv = options_sig.get("atm_iv")
            if atm_iv is not None and float(atm_iv) > 0:
                research_cache.record_iv(sym, as_of, float(atm_iv), source=str(options_sig.get("source") or "unknown"))
                options_sig["iv_history"] = research_cache.compute_iv_rank(sym, float(atm_iv), as_of)

        record = {
            "ticker": sym,
            "run_date": as_of.isoformat(),
            "market": snap.to_dict(),
            "sec": sec_profile,
            "short_interest": short_summary,
            "ats_footprint": ats_summary,
            "earnings": earnings_sig,
            "options_flow": options_sig,
        }
        pre = next((item for item in pass2_selected if item["ticker"] == sym), None)
        if pre is not None:
            record["pass1"] = pre
        cache.upsert_record(as_of.isoformat(), sym, record)
        ingested += 1

    # Bucket 4 ETF & multi-asset sleeve ingestion (OHLCV + options flow; no corporate SEC filings needed)
    etf_ingested = 0
    if cfg.etf_sleeve_enabled and (not args.tickers or etf_only) and not getattr(args, "skip_etfs", False):
        etf_list = (
            [t for t in ("SPY", "QQQ", "GLD", "TLT", "XLK", "IBIT") if t not in cfg.do_not_trade]
            if args.smoke
            else cfg.all_etf_tickers
        )
        cat_map = cfg.etf_category_map
        missing_etfs = [t for t in etf_list if t not in snapshots]
        if missing_etfs:
            try:
                etf_snaps = fetch_bulk_ohlcv_snapshots(
                    missing_etfs,
                    chunk_size=cfg.ohlcv_chunk_size,
                    use_stooq_fallback=False,
                )
                snapshots.update(etf_snaps)
            except Exception as exc:
                print(f"warning: ETF sleeve OHLCV fetch failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        for sym in etf_list:
            snap = snapshots.get(sym)
            if snap is None:
                continue
            snap.quote_type = "ETF"
            cat = cat_map.get(sym, "sector_thematic")
            is_lev = cat == "tactical_leveraged"
            opt_sig = (
                OptionsFlowSummary(source="skipped").to_dict()
                if skip_options
                else fetch_options_flow(sym, snap.close, as_of, yf_session=yf_session, max_expirations=2)
            )
            if opt_sig.get("has_options"):
                options_loaded += 1
                atm_iv = opt_sig.get("atm_iv")
                if atm_iv is not None and float(atm_iv) > 0:
                    research_cache.record_iv(sym, as_of, float(atm_iv), source=str(opt_sig.get("source") or "unknown"))
                    opt_sig["iv_history"] = research_cache.compute_iv_rank(sym, float(atm_iv), as_of)
            etf_rec = {
                "ticker": sym,
                "run_date": as_of.isoformat(),
                "asset_class": "ETF",
                "etf_category": cat,
                "is_leveraged_etf": is_lev,
                "market": snap.to_dict(),
                "sec": {},
                "short_interest": {},
                "earnings": {},
                "options_flow": opt_sig,
            }
            cache.upsert_record(as_of.isoformat(), sym, etf_rec)
            etf_ingested += 1

    # Persist benchmark macro snapshot (timed: part of the work after enrichment, see _post_enrich_estimate)
    post_started = time.monotonic()
    iwm_snap = snapshots.get("IWM")
    spy_snap = snapshots.get("SPY")
    breadth_pool = {k: v for k, v in snapshots.items() if k not in {"SPY", "IWM"} and getattr(v, "quote_type", "EQUITY") != "ETF"}
    market_breadth = compute_market_breadth(breadth_pool) if breadth_pool else None
    macro = fetch_macro_context(
        as_of=as_of,
        iwm_close=iwm_snap.close if iwm_snap else None,
        iwm_sma50=iwm_snap.sma50 if iwm_snap else None,
        research_cache=research_cache,
        market_breadth=market_breadth,
    )
    macro_dict = macro.to_dict()
    if spy_snap and spy_snap.recent_ohlc and len(spy_snap.recent_ohlc) >= 5:
        first_c = float(spy_snap.recent_ohlc[0]["close"])
        last_c = float(spy_snap.recent_ohlc[-1]["close"])
        if first_c > 0:
            macro_dict["spy_recent_return"] = round(last_c / first_c - 1.0, 4)
    cache.upsert_record(as_of.isoformat(), "__MACRO__", macro_dict)

    feeds.update({
        "sec_profiles_ok": sec_ok,
        "sec_profiles_failed": sec_failed,
        "sec_blocked": bool(getattr(sec_client, "_blocked", False)),
        "sec_ticker_list": getattr(sec_client, "cik_map_source", None),
    })

    print(
        json.dumps(
            {
                "run_date": as_of.isoformat(),
                "mode": mode,
                "us_directory_total": total_directory_size or universe_size,
                "universe_scanned": universe_size,
                "pass1_ohlcv_loaded": pass1_downloaded,
                "pass2_long_qualifiers": sum(1 for x in pass2_selected if x["side"] == "LONG"),
                "pass2_short_qualifiers": sum(1 for x in pass2_selected if x["side"] == "SHORT"),
                "pass2_fundamentals_first": fundamental_prescreen_count,
                "pass2_cut_by_time_budget": cut_by_budget,
                "pass2_floor_shortfall": floor_shortfall,
                "pass2_seconds": round(post_started - pass2_started, 1),
                "pass2_post_seconds": round(time.monotonic() - post_started, 1),
                "finnhub_calendar": "bulk" if calendar else ("off: no key" if calendar is None else "bulk empty"),
                "ingested_tickers": ingested,
                "etf_ingested": etf_ingested,
                "iwm_as_of": iwm_snap.as_of if iwm_snap else None,
                "options_flow_loaded": options_loaded,
                "feeds": feeds,
                "macro": macro_dict,
            },
            indent=2,
        )
    )
    return 0


def _plain_english_summary(c: dict[str, Any]) -> str:
    direction = c["direction"]
    move = "go up" if direction == "LONG" else "go down"
    risk_usd = abs(c["ref_price"] - c["stop_price"])
    reward_usd = abs(c["target_price"] - c["ref_price"])
    horizon_plain = (
        "1 to 5 days"
        if c["horizon"] == "1-5d"
        else ("2 to 8 weeks" if c["horizon"] == "2-8w" else "1 to 6+ months")
    )
    explanation = (
        f"This is a {horizon_plain} idea expecting the stock to {move}. "
        f"You risk ${risk_usd:.2f} per share to aim for ${reward_usd:.2f} per share in profit "
        f"(${c['reward_risk_ratio']:.2f} of potential reward for every $1.00 risked)."
    )
    drivers = "; ".join(c.get("reasons", []))
    if direction == "SHORT" and "Accrual divergence" in drivers:
        explanation += " Reported profits are running far ahead of real cash coming in."
    elif direction == "SHORT" and "Altman Z" in drivers:
        explanation += " Balance-sheet checks point to tight financial footing."
    elif direction == "LONG" and "FCF/EV" in drivers:
        explanation += " The business brings in strong free cash relative to its price while growing sales."
    elif direction == "LONG" and "Quality Growth" in drivers:
        explanation += " Sales are growing rapidly and real cash flow is backing up reported profits."
    elif direction == "LONG" and "breakout" in drivers.lower():
        explanation += " Buyers stepped in heavily and pushed the stock above recent highs."
    elif direction == "SHORT" and "Breakdown" in drivers:
        explanation += " Heavy selling pushed the stock below its recent price floor."
    return explanation


def _select_balanced_bucket(
    items: list[dict[str, Any]],
    long_slots: int,
    short_slots: int,
    total_cap: int,
) -> list[dict[str, Any]]:
    """Reserve dedicated slots for Investing (LONG) and SHORT setups before backfilling."""
    longs = sorted([x for x in items if x["direction"] == "LONG"], key=lambda x: x["score"], reverse=True)
    shorts = sorted([x for x in items if x["direction"] == "SHORT"], key=lambda x: x["score"], reverse=True)

    picked = longs[:long_slots] + shorts[:short_slots]
    if len(picked) < total_cap:
        leftovers = sorted(longs[long_slots:] + shorts[short_slots:], key=lambda x: x["score"], reverse=True)
        picked.extend(leftovers[: total_cap - len(picked)])
    return picked[:total_cap]


def _render_card_lines(c: dict[str, Any], b_idx: int) -> list[str]:
    direction = c["direction"]
    mc_s = f"${float(c['market_cap']):,.0f}" if c.get("market_cap") is not None else "N/A (ETF)"
    lines = [
        f"### [{direction}] {c['ticker']} — Bucket {b_idx} ({c['horizon']})",
        f"- **Plain-English Takeaway**: {_plain_english_summary(c)}",
        f"- **Ref Price**: ${c['ref_price']:.2f} | **RVOL**: {c['rvol_20d']:.2f}x | **Market Cap**: {mc_s}",
        (
            f"- **Entry Zone**: ${c['entry_low']:.2f} - ${c['entry_high']:.2f} | "
            f"**Stop Price**: ${c['stop_price']:.2f} | **Target Price**: ${c['target_price']:.2f} "
            f"(R:R {c['reward_risk_ratio']:.2f})"
        ),
        f"- **Deterministic Drivers**: {'; '.join(c.get('reasons', []))}",
    ]
    opt = c.get("options_flow") or {}
    if opt.get("has_options"):
        pc_str = f"{opt['put_call_volume_ratio']:.2f}" if opt.get("put_call_volume_ratio") is not None else "N/A"
        iv_str = f"{opt['atm_iv'] * 100:.1f}%" if opt.get("atm_iv") is not None else "N/A"
        spr_str = f"{opt['avg_atm_spread_pct'] * 100:.1f}%" if opt.get("avg_atm_spread_pct") is not None else "N/A"
        if opt.get("options_liquid"):
            liq_str = "Liquid"
        elif opt.get("avg_atm_spread_pct") is None and opt.get("quotes_available") is False:
            liq_str = "No live quotes"
        else:
            liq_str = "Thin/Wide"
        lines.append(
            f"- **Options Flow & Chain**: Bias {opt.get('flow_bias', 'NEUTRAL')} | "
            f"P/C Vol {pc_str} | Call Vol {opt.get('total_call_volume', 0):,} / Put Vol {opt.get('total_put_volume', 0):,} | "
            f"ATM IV {iv_str} | ATM Spread {spr_str} ({liq_str})"
        )
    elif opt:
        lines.append(f"- **Options Flow & Chain**: {options_unavailable_text(opt)}")
    pb = c.get("options_playbook") or {}
    if pb.get("steps"):
        if pb.get("available", True):
            side_word = "Call" if direction == "LONG" else "Put"
            title = f"How to Lay This Trade ({side_word} Options — Research Blueprint)"
        else:
            title = "How to Lay This Trade (Stock Shares)"
        lines.append(f"- **{title}**: {pb.get('recommended_vehicle', '')}")
        for step in pb["steps"]:
            lines.append(f"  - {step}")
    if c.get("warnings"):
        lines.append(f"- **Risk Flags**: {'; '.join(c['warnings'])}")
    if direction == "LONG":
        lines.append("- **How this fails (Invalidation)**: Break below stop level or adverse SEC/dilution catalyst.")
    else:
        lines.append("- **Squeeze / Upside Hazard**: Monitor float liquidity, FINRA short-vol spikes, and upside binary news.")
    lines.append("")
    return lines


def _render_sample_report(candidates_payload: dict[str, Any]) -> str:
    run_date = candidates_payload["run_date"]
    macro = candidates_payload.get("macro", {})
    prev_acc = candidates_payload.get("previous_day_accuracy", {})
    choppy = bool(macro.get("choppy_regime", False))
    regime_plain = (
        "Small-cap stocks (IWM) are trading below their 50-day trend, signaling a choppy, higher-risk market—be extra selective."
        if choppy
        else "Broad small-cap trend is steady—normal conviction thresholds apply."
    )

    all_longs: list[tuple[int, dict[str, Any]]] = []
    all_shorts: list[tuple[int, dict[str, Any]]] = []
    for b_idx in (1, 2, 3, 4):
        for c in candidates_payload["buckets"].get(f"bucket_{b_idx}", []):
            if c["direction"] == "LONG":
                all_longs.append((b_idx, c))
            else:
                all_shorts.append((b_idx, c))

    lines = [
        f"# Equity Pulse Daily Research Brief — {run_date}",
        "",
        "> Strictly research-only. All quantitative figures sourced deterministically from `candidates_"
        + f"{run_date}.json`.",
        "",
        "## Plain-English Summary",
        f"- **Market Mood**: {regime_plain}",
        f"- **Prior-Day Accuracy**: {prev_acc.get('plain_english_summary', 'No prior-day calls graded yet.')}",
        f"- **Dual-Strategy Overview**: Checked {candidates_payload['stats']['total_loaded']} stocks ({candidates_payload['stats']['passed_universe']} passed rules) -> {len(all_longs)} Investing (Long) and {len(all_shorts)} Short recommendations.",
        "",
        "## Prior-Day Recommendation Accuracy Review",
    ]

    prev_items = prev_acc.get("items", [])
    if prev_items:
        lines.append(
            f"- **Prior Run Date**: {prev_acc.get('previous_run_date')} | "
            f"**Beat IWM**: {prev_acc.get('beat_rate_pct')}% | "
            f"**Mean excess after costs**: {prev_acc.get('mean_excess_pct')}% | "
            f"**Next-day hit rate**: {prev_acc.get('hit_rate_pct')}% | "
            f"**Profit factor**: {prev_acc.get('profit_factor')}"
        )
        lines.append("")
        lines.append("| Ticker | Side | Bucket | Entry Ref | Latest Close | Return since ref | Verdict | Status |")
        lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for it in prev_items:
            lp = f"${it['latest_price']:.2f}" if it["latest_price"] is not None else "Pending"
            nr = f"{it['next_day_return_pct']:+.2f}%" if it["next_day_return_pct"] is not None else "Pending"
            lines.append(
                f"| {it['ticker']} | {it['direction']} | {it['bucket']} | ${it['ref_price']:.2f} | {lp} | {nr} | {it['verdict']} | {it['outcome_status']} |"
            )
        lines.append("")
    else:
        lines.append(f"_{prev_acc.get('plain_english_summary', 'No prior-day recommendations recorded yet.')}_")
        lines.append("")
    for c in prev_acc.get("closed_since_last_brief", []):
        lines.append(f"- {_closed_phrase(c)} (closed {c['closed_on']})")
    if prev_acc.get("closed_since_last_brief"):
        lines.append("")

    lines.extend(
        [
            "## Regime & Scorecard",
            f"- **Macro Regime**: VIX={macro.get('vix', 'N/A')} | IWM < SMA50={macro.get('iwm_below_sma50', False)} | Choppy={choppy}",
            f"- **Universe Screened**: {candidates_payload['stats']['total_loaded']} loaded, {candidates_payload['stats']['passed_universe']} passed liquidity/blocklist gates.",
            "",
            "## Investing Recommendations (Long)",
            "",
        ]
    )

    if all_longs:
        for b_idx, c in all_longs:
            lines.extend(_render_card_lines(c, b_idx))
    else:
        lines.append("_No Investing (Long) setups met all strict Stage 1 thresholds today._")
        lines.append("")

    lines.extend(["## Short Recommendations", ""])
    if all_shorts:
        for b_idx, c in all_shorts:
            lines.extend(_render_card_lines(c, b_idx))
    else:
        lines.append("_No Short setups met all strict Stage 1 thresholds today._")
        lines.append("")

    return "\n".join(lines)


def cmd_screen(args: argparse.Namespace) -> int:
    as_of = _parse_date(args.date)
    run_date = as_of.isoformat()
    cfg = load_universe_config()
    cache = MarketCacheStore()
    ledger = SignalLedger()

    records = cache.load_records(run_date)
    macro = records.pop("__MACRO__", {"as_of": run_date, "choppy_regime": False})

    b1: list[dict[str, Any]] = []
    b2: list[dict[str, Any]] = []
    b3: list[dict[str, Any]] = []
    b4: list[dict[str, Any]] = []
    rejected: dict[str, str] = {}
    passed_count = 0
    etf_passed_count = 0

    spy_ret = macro.get("spy_recent_return")
    if spy_ret is None and "SPY" in records:
        bars = (records["SPY"].get("market") or {}).get("recent_ohlc") or []
        if len(bars) >= 5 and bars[0].get("close") and bars[-1].get("close"):
            spy_ret = float(bars[-1]["close"]) / float(bars[0]["close"]) - 1.0

    for ticker, rec in sorted(records.items()):
        is_etf_rec = str(rec.get("asset_class", "")).upper() == "ETF" or (
            cfg.etf_sleeve_enabled and str((rec.get("market") or {}).get("quote_type", "")).upper() == "ETF"
            and ticker in cfg.etf_category_map
        )
        if is_etf_rec:
            if not cfg.etf_sleeve_enabled:
                rejected[ticker] = "etf_sleeve_disabled"
                continue
            ok_e, reason_e = passes_etf_filter(rec, cfg)
            if not ok_e:
                rejected[ticker] = reason_e
                continue
            etf_passed_count += 1
            cd_days = cfg.bucket_4_leveraged_cooldown_days if rec.get("is_leveraged_etf") else cfg.cooldown_days.get(4, 10)
            cd_ok, _ = passes_cooldown_filter(ticker, 4, as_of, False, cfg, ledger, cooldown_override=cd_days)
            if not cd_ok:
                continue
            b4.extend(score_bucket_4(rec, cfg, macro=macro, spy_return=spy_ret))
            continue

        ok, reason = passes_universe_filter(rec, cfg)
        if not ok:
            rejected[ticker] = reason
            continue
        passed_count += 1
        has_24h_sec = bool(rec.get("sec", {}).get("has_recent_24h_filing"))

        for bucket_idx, scorer, sink in (
            (1, score_bucket_1, b1),
            (2, score_bucket_2, b2),
            (3, score_bucket_3, b3),
        ):
            cd_ok, _ = passes_cooldown_filter(ticker, bucket_idx, as_of, has_24h_sec, cfg, ledger)
            if not cd_ok:
                continue
            sink.extend(scorer(rec, cfg))

    cap = cfg.max_candidates_per_bucket
    b1_bal = _select_balanced_bucket(b1, cfg.long_slots_per_bucket, cfg.short_slots_per_bucket, cap)
    b2_bal = _select_balanced_bucket(b2, cfg.long_slots_per_bucket, cfg.short_slots_per_bucket, cap)
    b3_bal = _select_balanced_bucket(b3, cfg.long_slots_per_bucket, cfg.short_slots_per_bucket, cap)
    # Cap tactical leveraged/inverse ETFs per side so core unleveraged ETFs stay primary
    max_lev = max(0, int(cfg.etf_max_leveraged_per_side))
    b4_filtered: list[dict[str, Any]] = []
    lev_counts = {"LONG": 0, "SHORT": 0}
    for item in sorted(b4, key=lambda x: x["score"], reverse=True):
        if item.get("is_leveraged_etf"):
            side_k = item["direction"]
            if lev_counts[side_k] >= max_lev:
                continue
            lev_counts[side_k] += 1
        b4_filtered.append(item)
    b4_bal = _select_balanced_bucket(b4_filtered, cfg.long_slots_per_bucket, cfg.short_slots_per_bucket, cap)

    payload = {
        "run_date": run_date,
        "macro": macro,
        "previous_day_accuracy": ledger.get_previous_day_accuracy(as_of),
        "scorecard": ledger.get_scorecard(as_of, cfg=cfg),
        "stats": {
            "total_loaded": len(records),
            "passed_universe": passed_count,
            "etf_passed": etf_passed_count,
            "rejected": rejected,
        },
        "buckets": {
            "bucket_1": b1_bal,
            "bucket_2": b2_bal,
            "bucket_3": b3_bal,
            "bucket_4": b4_bal,
        },
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f"candidates_{run_date}.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    result_summary: dict[str, Any] = {
        "candidates_path": str(out_path),
        "counts": {
            "bucket_1": len(payload["buckets"]["bucket_1"]),
            "bucket_2": len(payload["buckets"]["bucket_2"]),
            "bucket_3": len(payload["buckets"]["bucket_3"]),
            "bucket_4": len(payload["buckets"]["bucket_4"]),
        },
    }

    if args.write_sample_report:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        rep_path = REPORTS_DIR / f"{run_date}.md"
        rep_path.write_text(_render_sample_report(payload), encoding="utf-8")
        html_path, index_path = write_report_dashboard(rep_path, out_path, output_dir=REPORTS_DIR)
        result_summary["report_path"] = str(rep_path)
        result_summary["html_path"] = str(html_path)
        result_summary["index_html_path"] = str(index_path)

    print(json.dumps(result_summary, indent=2))
    return 0


def cmd_validate_report(args: argparse.Namespace) -> int:
    res = validate_report(Path(args.report), Path(args.candidates))
    print(
        json.dumps(
            {"ok": res.ok, "cards_checked": res.cards_checked, "errors": res.errors},
            indent=2,
        )
    )
    return 0 if res.ok else 1


def cmd_record_ledger(args: argparse.Namespace) -> int:
    run_date = _parse_date(args.date).isoformat()
    res = validate_report(Path(args.report), Path(args.candidates))
    if not res.ok:
        print(json.dumps({"recorded": 0, "errors": res.errors}, indent=2), file=sys.stderr)
        return 1
    ledger = SignalLedger()
    cfg = load_universe_config()
    # The driver passes the hash it computed (it alone knows the analyst call settings); the bare hash otherwise
    setup_hash = getattr(args, "setup_hash", None) or compute_setup_hash(cfg.llm_model)
    model_id = args.model_id or cfg.llm_model  # the exact ID the critic call reported; the alias otherwise
    ids = []
    for sig in res.parsed_signals:
        sig["run_date"] = run_date
        sig["setup_hash"] = setup_hash
        sig["model_id"] = model_id
        sig_id = ledger.record_signal(sig, cfg=cfg)  # 0 = already recorded for this day (unique index)
        if sig_id:
            ids.append(sig_id)
    if ids:
        record_setup_if_new(DATA_DIR, setup_hash, model_id, run_date)
    print(json.dumps({"recorded": len(ids), "signal_ids": ids}, indent=2))
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    port_path = Path(args.portfolio) if getattr(args, "portfolio", None) else None
    out = send_notifications(Path(args.report), dry_run=args.dry_run, portfolio_path=port_path)
    print(json.dumps(out, indent=2))
    return 0


def cmd_check_covered_calls(args: argparse.Namespace) -> int:
    """Refresh live market/options quotes on 100+ share holdings and notify when covered-call timing is ADVANTAGEOUS_NOW."""
    from src.portfolio import (
        DEFAULT_CORE_MIN_USD,
        build_portfolio_analysis,
        default_orders_path,
        default_positions_path,
    )

    load_env()
    as_of = _parse_date(args.date)
    pos_path = Path(args.positions) if args.positions else default_positions_path(DATA_DIR)
    if not pos_path.exists():
        print(json.dumps({"ok": False, "error": f"Positions file not found: {pos_path}"}), file=sys.stderr)
        return 1
    orders_path: Path | None = None
    if getattr(args, "orders", None):
        orders_path = Path(args.orders)
    else:
        cand_orders = default_orders_path(pos_path.parent)
        if cand_orders.exists():
            orders_path = cand_orders

    analysis = build_portfolio_analysis(
        pos_path,
        as_of=as_of,
        cfg=load_universe_config(),
        core_min_usd=float(args.core_min if args.core_min is not None else DEFAULT_CORE_MIN_USD),
        taxable=not bool(args.tax_advantaged),
        refresh_market=True,
        include_options=True,
        candidates_payload=None,
        cache_records=None,
        orders_path=orders_path,
    )
    core_positions = analysis.get("core_positions") or []
    priced_sources = [str(p.get("price_source") or "") for p in core_positions if p.get("price_source")]
    live_priced_count = sum(1 for src in priced_sources if src.startswith("live"))
    opps = (analysis.get("risk_diagnostics") or {}).get("options_opportunities") or []
    if priced_sources and live_priced_count == 0 and not opps:
        payload = {
            "ok": False,
            "as_of": as_of.isoformat(),
            "positions_source": str(pos_path),
            "error": "live_market_fetch_failed",
            "core_positions_count": len(core_positions),
            "live_priced_count": 0,
            "hint": "All live quote and option downloads failed. Check network access or run outside the sandbox.",
        }
        print(json.dumps(payload, indent=2, default=str))
        return 1

    if args.save_portfolio:
        out_path = DATA_DIR / f"portfolio_{as_of.isoformat()}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(analysis, indent=2, default=str), encoding="utf-8")

    state_path = Path(args.state_file) if args.state_file else (DATA_DIR / "covered_call_alerts_state.json")
    alert_res = send_covered_call_alerts(
        analysis,
        as_of=as_of.isoformat(),
        state_path=state_path,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        require_pre_earnings=bool(args.require_pre_earnings),
        require_above_cost=bool(args.require_above_cost),
    )
    summary_counts: dict[str, int] = {}
    watchlist: list[dict[str, Any]] = []
    for o in opps:
        st = str(o.get("timing_status") or "UNKNOWN")
        summary_counts[st] = summary_counts.get(st, 0) + 1
        if st in {"ADVANTAGEOUS_NOW", "WAIT_FOR_BOUNCE", "WAIT_LOW_YIELD", "HOLD_OFF_TAX_HARVEST"}:
            c = o.get("target_contract") or {}
            watchlist.append(
                {
                    "symbol": o.get("symbol"),
                    "timing_status": st,
                    "uncovered_contracts": o.get("uncovered_contracts"),
                    "live_price": o.get("live_price"),
                    "avg_cost": o.get("avg_cost"),
                    "trigger_zone": o.get("trigger_zone"),
                    "expiration": c.get("expiration") or o.get("expiration"),
                    "strike": c.get("strike"),
                    "mid": c.get("mid"),
                    "spread_pct": c.get("spread_pct"),
                    "open_interest": c.get("open_interest"),
                    "annualized_yield_pct": c.get("annualized_yield_pct"),
                    "expires_before_earnings": o.get("expires_before_earnings"),
                    "reason": o.get("reason"),
                }
            )
    payload = {
        "ok": True,
        "as_of": as_of.isoformat(),
        "positions_source": str(pos_path),
        "status_counts": summary_counts,
        "watchlist": watchlist,
        "notification": alert_res,
    }
    print(json.dumps(payload, indent=2, default=str))
    return 0


def cmd_render_html(args: argparse.Namespace) -> int:
    rep_path = Path(args.report)
    cand_path = Path(args.candidates) if args.candidates else None
    port_path = Path(args.portfolio) if getattr(args, "portfolio", None) else None
    out_dir = Path(args.output_dir) if args.output_dir else rep_path.parent
    dated_html, index_html = write_report_dashboard(
        rep_path, cand_path, output_dir=out_dir,
        ctx=None if getattr(args, "no_status", False) else _page_ctx(rep_path.stem, list(getattr(args, "banner", []) or [])),
        portfolio_path=port_path,
    )
    print(json.dumps({"html_path": str(dated_html), "index_html_path": str(index_html)}, indent=2))
    return 0


def cmd_export_tos(args: argparse.Namespace) -> int:
    """Export thinkorswim watchlist CSV and thinkScript upper-chart levels overlay."""
    from src.tos_export import write_tos_exports

    rep_path = Path(args.report)
    cand_path = Path(args.candidates) if getattr(args, "candidates", None) else None
    port_path = Path(args.portfolio) if getattr(args, "portfolio", None) else None
    out_dir = Path(args.output_dir) if getattr(args, "output_dir", None) else rep_path.parent
    result = write_tos_exports(
        rep_path,
        candidates_path=cand_path,
        portfolio_path=port_path,
        output_dir=out_dir,
        cfg=load_universe_config(),
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_assess_performance(args: argparse.Namespace) -> int:
    """Run since-inception performance assessment when a hard-coded checkpoint or 20/10 milestone is due."""
    from src.assessment import run_assessment_checkpoint

    as_of = _parse_date(args.date)
    cfg = load_universe_config()
    out = run_assessment_checkpoint(
        as_of=as_of,
        ledger=SignalLedger(),
        cfg=cfg,
        data_dir=DATA_DIR,
        reports_dir=REPORTS_DIR,
        if_due=bool(args.if_due) and not bool(args.force),
        force=bool(args.force),
        out_md=Path(args.out_md) if args.out_md else None,
        out_json=Path(args.out_json) if args.out_json else None,
    )
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_analyze_portfolio(args: argparse.Namespace) -> int:
    """Parse brokerage positions CSV, refresh live prices/options on core holdings, and write portfolio JSON."""
    from src.portfolio import (
        DEFAULT_CORE_MIN_USD,
        build_portfolio_analysis,
        default_orders_path,
        default_positions_path,
        render_deterministic_portfolio_markdown,
    )

    load_env()
    as_of = _parse_date(args.date)
    pos_path = Path(args.positions) if args.positions else default_positions_path(DATA_DIR)
    if not pos_path.exists():
        print(json.dumps({"ok": False, "error": f"Positions file not found: {pos_path}"}), file=sys.stderr)
        return 1
    orders_path: Path | None = None
    if getattr(args, "orders", None):
        orders_path = Path(args.orders)
    else:
        cand_orders = default_orders_path(pos_path.parent)
        if cand_orders.exists():
            orders_path = cand_orders
    cand_payload = None
    if args.candidates and Path(args.candidates).exists():
        cand_payload = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    cache_records = None
    if not args.no_cache:
        try:
            cache_records = MarketCacheStore().load_records(as_of.isoformat())
        except Exception:
            cache_records = None

    analysis = build_portfolio_analysis(
        pos_path,
        as_of=as_of,
        cfg=load_universe_config(),
        core_min_usd=float(args.core_min if args.core_min is not None else DEFAULT_CORE_MIN_USD),
        taxable=not bool(args.tax_advantaged),
        refresh_market=not bool(args.no_refresh),
        include_options=not bool(args.skip_options),
        candidates_payload=cand_payload,
        cache_records=cache_records,
        orders_path=orders_path,
    )
    out_path = Path(args.output) if args.output else (DATA_DIR / f"portfolio_{as_of.isoformat()}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(analysis, indent=2, default=str), encoding="utf-8")
    if args.write_markdown:
        md_path = Path(args.write_markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_deterministic_portfolio_markdown(analysis), encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": True,
                "portfolio_json": str(out_path),
                "summary": analysis["summary"],
                "conflicting_pairs": len(analysis["risk_diagnostics"]["conflicting_pairs"]),
                "open_orders_count": analysis["summary"].get("open_orders_count", 0),
                "screen_overlaps": analysis["risk_diagnostics"]["screen_overlaps"],
            },
            indent=2,
        )
    )
    return 0


# ---- commands that expose the colleague fork's runner-only features to the Antigravity workflow ----------------
# The fork runs these steps inside its Claude Code driver (run_daily.py). Here workflows/daily_scan.py calls them
# through the CLI, so each one is a small, deterministic, research-only command.

RUNS_PATH_NAME = "runs.jsonl"


def cmd_enrich(args: argparse.Namespace) -> int:
    """Industry funds, small-cap sector fund, peer valuation, and Lazy Prices 10-Q/10-K diff on every candidate."""
    from src.enrich import enrich_candidates, needs_enrichment
    from src.ingest.lazy_prices import fetch_lazy_prices_for_ticker

    path = Path(args.candidates)
    skip_lp = bool(getattr(args, "skip_lazy_prices", False))
    if args.only_if_missing and not needs_enrichment(path) and skip_lp:
        print(json.dumps({"enriched": False, "reason": "already enriched"}))
        return 0
    deadline = time.monotonic() + float(args.budget_sec) if args.budget_sec else None
    research_cache = ResearchCache(path.parent / "research_cache.db")
    from src.ingest.catalyst_intel import (
        CatalystIntelStore,
        fetch_or_cache_8k_summary,
        get_or_fetch_company_news,
    )

    catalyst_store = CatalystIntelStore(path.parent / "catalyst_intel.db")
    sec_client = SecEdgarClient()
    sec_client.cik_cache_path = path.parent / "sec_ticker_map.json"
    sec_client.frames_cache_dir = path.parent / "sec_frames"
    sec_client.research_cache = research_cache
    sec_client.catalyst_store = catalyst_store
    lp_fetcher = None
    if not skip_lp:
        lp_fetcher = lambda sym, cik=None: fetch_lazy_prices_for_ticker(
            sec_client, sym, cik=cik, research_cache=research_cache
        )
    news_fetcher = lambda sym, end: get_or_fetch_company_news(
        sym, end, catalyst_store, fetcher=fetch_finnhub_company_news
    )

    def _eight_k_fetcher(sym: str, cik: int | None, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not cik or not events:
            return []
        summaries: list[dict[str, Any]] = []
        for ev in events[:2]:
            res = fetch_or_cache_8k_summary(sec_client, catalyst_store, cik=int(cik), ticker=sym, event=ev)
            if res is not None:
                summaries.append(res)
        return summaries

    enrich_candidates(
        path,
        give_up=(lambda: time.monotonic() > deadline) if deadline else None,
        lazy_prices_fetcher=lp_fetcher,
        news_fetcher=news_fetcher,
        eight_k_fetcher=_eight_k_fetcher,
    )
    print(json.dumps({"enriched": True, "candidates": str(path), "lazy_prices": not skip_lp}))
    return 0


def cmd_portfolio_guard(args: argparse.Namespace) -> int:
    """Apply deterministic portfolio correlation, sector concentration, and risk-budget checks to candidates."""
    from src.portfolio_guard import apply_portfolio_guard

    out = apply_portfolio_guard(
        Path(args.candidates),
        portfolio_path=Path(args.portfolio) if getattr(args, "portfolio", None) else None,
        max_risk_per_trade_pct=float(args.max_risk_pct),
        max_position_pct=float(args.max_position_pct),
        max_sector_pct=float(args.max_sector_pct),
    )
    print(json.dumps(out, indent=2))
    return 0


def cmd_factor_attribution(args: argparse.Namespace) -> int:
    """Run local read-only factor attribution over `signal_ledger.db`."""
    from src.attribution import build_factor_attribution, format_attribution_markdown

    report = build_factor_attribution(
        min_samples=int(args.min_samples),
        use_shadow=bool(args.shadow),
    )
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_attribution_markdown(report))
    return 0


def cmd_state_sync(args: argparse.Namespace) -> int:
    """Pull, pack, upload, or push authoritative public research databases via GitHub Releases."""
    from src.state_sync import GitHubReleaseStateSync, detect_github_repo, detect_github_token, pack_state_to_dir

    data_dir = Path(args.data_dir) if getattr(args, "data_dir", None) else DATA_DIR
    if args.action == "pack":
        if not getattr(args, "bundle_dir", None):
            print("error: --bundle-dir is required for state-sync pack", file=sys.stderr)
            return 1
        out = pack_state_to_dir(data_dir, Path(args.bundle_dir), skip_ohlcv=bool(args.skip_ohlcv))
        print(json.dumps(out, indent=2))
        return 0

    repo = detect_github_repo(getattr(args, "repo", None))
    token = detect_github_token()
    sync = GitHubReleaseStateSync(repo, token=token)
    if args.action == "pull":
        out = sync.pull_state(data_dir, tag=args.tag, skip_ohlcv=bool(args.skip_ohlcv))
    elif args.action == "upload-dir":
        if not getattr(args, "bundle_dir", None):
            print("error: --bundle-dir is required for state-sync upload-dir", file=sys.stderr)
            return 1
        out = sync.upload_packed_dir(
            Path(args.bundle_dir),
            tag=args.tag,
            weekly_backup=bool(args.weekly_backup),
            as_of=_parse_date(args.date) if getattr(args, "date", None) else None,
        )
    else:
        out = sync.push_state(
            data_dir,
            tag=args.tag,
            skip_ohlcv=bool(args.skip_ohlcv),
            weekly_backup=bool(args.weekly_backup),
            as_of=_parse_date(args.date) if getattr(args, "date", None) else None,
        )
    print(json.dumps(out, indent=2))
    return 0


def cmd_watchdog(args: argparse.Namespace) -> int:
    """Run the Smart Budget Watchdog & Self-Improvement agent."""
    from src.watchdog import run_watchdog

    out = run_watchdog(
        as_of=_parse_date(args.date) if getattr(args, "date", None) else None,
        mode=args.mode,
        allow_pr=bool(args.allow_pr),
        dry_run=bool(args.dry_run),
        repo=getattr(args, "repo", None),
    )
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_schwab_auth(args: argparse.Namespace) -> int:
    """Complete read-only Charles Schwab OAuth 2.0 3-legged login and store tokens locally (never printed)."""
    from src.ingest.schwab_client import SchwabAuthError, SchwabReadOnlyClient, build_authorize_url

    client = SchwabReadOnlyClient()
    if not client.app_key or not client.app_secret:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "Set SCHWAB_APP_KEY, SCHWAB_APP_SECRET, and SCHWAB_CALLBACK_URL in equity-pulse/.env first.",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    auth_url = build_authorize_url(client.app_key, client.callback_url)
    if getattr(args, "print_url_only", False):
        print(json.dumps({"ok": True, "authorize_url": auth_url, "callback_url": client.callback_url}, indent=2))
        return 0

    raw_cb = getattr(args, "callback_response", None)
    if not raw_cb:
        if getattr(args, "open_browser", False):
            import webbrowser

            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        print("\n1. Open this URL in your browser and approve read-only access:\n", file=sys.stderr)
        print(f"   {auth_url}\n", file=sys.stderr)
        print(
            "2. After login, your browser will redirect to your callback URL (it may show a connection-refused page; "
            "that is normal). Copy the FULL URL from the browser address bar and paste it below.\n",
            file=sys.stderr,
        )
        raw_cb = input("Paste full redirect URL (or authorization code): ").strip()

    try:
        status = client.exchange_authorization_code(raw_cb)
    except SchwabAuthError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "status": status}, indent=2))
    return 0


def cmd_schwab_reauth_check(args: argparse.Namespace) -> int:
    """Check Schwab 7-day refresh token expiry; optionally notify, write brief reminder, or open browser to re-auth."""
    from src.ingest.schwab_client import SchwabAuthError, run_schwab_reauth_check

    try:
        res = run_schwab_reauth_check(
            warn_before_hours=float(args.warn_hours),
            open_browser=bool(args.open_browser),
            notify=bool(args.notify),
            dry_run=bool(args.dry_run),
            force=bool(args.force),
            out_md=Path(args.out_md) if getattr(args, "out_md", None) else None,
        )
    except SchwabAuthError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, **res}, indent=2, default=str))
    return 0


def cmd_schwab_status(args: argparse.Namespace) -> int:
    """Check non-secret Charles Schwab OAuth token status and optional read-only test quote."""
    from src.ingest.schwab_client import SchwabReadOnlyClient

    client = SchwabReadOnlyClient()
    out: dict[str, Any] = {"ok": True, "status": client.token_status()}
    if getattr(args, "test_quote", None):
        sym = str(args.test_quote).strip().upper()
        try:
            q = client.get_quotes([sym])
            entry = q.get(sym) or {}
            quote = entry.get("quote") if isinstance(entry.get("quote"), dict) else entry
            out["test_quote"] = {
                "symbol": sym,
                "lastPrice": quote.get("lastPrice"),
                "bidPrice": quote.get("bidPrice"),
                "askPrice": quote.get("askPrice"),
            }
        except Exception as exc:
            out["ok"] = False
            out["test_quote_error"] = str(exc)
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


def cmd_schwab_sync(args: argparse.Namespace) -> int:
    """Pull read-only Schwab positions and open orders into data/positions.csv and data/orders.csv."""
    from src.ingest.schwab_client import SchwabReadOnlyClient
    from src.schwab_sync import sync_schwab_portfolio

    client = SchwabReadOnlyClient()
    try:
        res = sync_schwab_portfolio(
            client,
            positions_path=Path(args.positions) if getattr(args, "positions", None) else None,
            orders_path=Path(args.orders) if getattr(args, "orders", None) else None,
            account_hash=getattr(args, "account_hash", None),
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    return 0


def cmd_check_intraday(args: argparse.Namespace) -> int:
    """Check live Schwab quotes against today's surviving setup Entry Zones, Stops, and Targets."""
    from src.ingest.schwab_client import SchwabReadOnlyClient
    from src.intraday_alerts import latest_report_paths, run_intraday_alert_check
    from src.tos_export import extract_tos_data

    rep = Path(args.report) if getattr(args, "report", None) else None
    cand = Path(args.candidates) if getattr(args, "candidates", None) else None
    if rep is None:
        rep, auto_cand = latest_report_paths(REPORTS_DIR, DATA_DIR)
        cand = cand or auto_cand
    if rep is None or not rep.exists():
        print(json.dumps({"ok": False, "error": "No dated report found in reports/."}), file=sys.stderr)
        return 1

    cand_payload = json.loads(cand.read_text(encoding="utf-8")) if cand and cand.exists() else None
    data = extract_tos_data(rep.read_text(encoding="utf-8"), cand_payload, None, cfg=load_universe_config())
    syms = [s["ticker"] for s in data["setups"]]
    live_quotes: dict[str, Any] = {}
    if syms:
        try:
            live_quotes = SchwabReadOnlyClient().get_quotes(syms)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"Schwab live quote fetch failed: {exc}"}), file=sys.stderr)
            return 1

    res = run_intraday_alert_check(
        rep,
        cand,
        live_quotes,
        as_of=args.date,
        state_path=Path(args.state_file) if getattr(args, "state_file", None) else None,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(res, indent=2, default=str))
    return 0


def cmd_cloud_daily(args: argparse.Namespace) -> int:
    """Run the headless full multi-agent daily scan (GitHub Actions / cloud travel runner)."""
    from src.cloud_runner import run_cloud_daily

    res = run_cloud_daily(
        run_date=args.date,
        smoke=bool(args.smoke),
        tickers=args.tickers,
        dry_run_notify=bool(args.dry_run),
        max_writeups=int(args.max_writeups),
        max_workers=int(args.max_workers),
    )
    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("ok") else 1


def cmd_record_shadow(args: argparse.Namespace) -> int:
    """Write every screen candidate to the shadow tables (the screen-alone baseline the critic is judged against)."""
    payload = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    cfg = load_universe_config()
    run_date = _parse_date(args.date).isoformat()
    added = SignalLedger().record_shadow_candidates(
        payload, run_date, setup_hash=compute_setup_hash(cfg.llm_model), model_id=cfg.llm_model)
    print(json.dumps({"shadow_rows_added": added}))
    return 0


def cmd_repair_report(args: argparse.Namespace) -> int:
    """Code pass over the critic's brief before validation: rewrite level lines from the screen JSON, flag figures that
    match nothing, cut only a failing card, and add the extra sections the workflow hands in."""
    from src.validate import REJECTED_HEADING, insert_section, repair_report

    rep = Path(args.report)
    payload = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    text, notes = repair_report(rep.read_text(encoding="utf-8"), payload, load_universe_config())
    extra = [ln.strip() for ln in (args.rejected or []) if ln and ln.strip()]
    extra = [ln if ln.startswith("- ") else f"- {ln}" for ln in extra if ln.split(" ")[0].lstrip("- ") not in text]
    if extra:
        lines = "".join(ln + "\n" for ln in extra)
        text = (text.replace(REJECTED_HEADING + "\n", REJECTED_HEADING + "\n" + lines, 1) if REJECTED_HEADING in text
                else insert_section(text, REJECTED_HEADING, lines))
    if args.open_picks_file and Path(args.open_picks_file).exists() and "## Open Picks Check" not in text:
        check = Path(args.open_picks_file).read_text(encoding="utf-8").strip()
        if check:
            text = insert_section(text, "## Open Picks Check", check)
    if getattr(args, "portfolio_file", None) and Path(args.portfolio_file).exists() and "## Portfolio Action Plan" not in text:
        port_md = Path(args.portfolio_file).read_text(encoding="utf-8").strip()
        if port_md:
            text = insert_section(text, "## Portfolio Action Plan", port_md)
    if getattr(args, "assessment_file", None) and Path(args.assessment_file).exists() and "## Performance Assessment" not in text:
        assess_md = Path(args.assessment_file).read_text(encoding="utf-8").strip()
        if assess_md:
            text = insert_section(text, "## Performance Assessment", assess_md)
    if getattr(args, "reminders_file", None) and Path(args.reminders_file).exists() and "## Scheduled Reminders" not in text:
        rem_md = Path(args.reminders_file).read_text(encoding="utf-8").strip()
        if rem_md:
            text = insert_section(text, "## Scheduled Reminders", rem_md)
    rep.write_text(text, encoding="utf-8")
    print(json.dumps(notes, indent=2, default=str))
    return 0


def cmd_reminders(args: argparse.Namespace) -> int:
    """Manage or evaluate scheduled Equity Pulse position/strategy reminders."""
    from src.reminders import add_reminder, default_reminders_path, evaluate_due_reminders, load_reminders

    rem_path = Path(args.file) if getattr(args, "file", None) else default_reminders_path(DATA_DIR)
    action = args.reminders_action
    if action == "list":
        print(json.dumps({"reminders_path": str(rem_path), "reminders": load_reminders(rem_path)}, indent=2))
        return 0
    if action == "add":
        entry = add_reminder(
            symbol=args.symbol,
            remind_on=_parse_date(args.date).isoformat(),
            event_date=_parse_date(args.event_date).isoformat() if args.event_date else None,
            title=args.title,
            note=args.note,
            only_if_held=not bool(args.always),
            reminder_id=args.id,
            path=rem_path,
        )
        print(json.dumps({"ok": True, "reminder": entry, "reminders_path": str(rem_path)}, indent=2))
        return 0
    if action == "check-due":
        as_of = _parse_date(args.date)
        port_payload = None
        if args.portfolio and Path(args.portfolio).exists():
            port_payload = json.loads(Path(args.portfolio).read_text(encoding="utf-8"))
        out = evaluate_due_reminders(
            as_of,
            portfolio_payload=port_payload,
            path=rem_path,
            mark_triggered=bool(args.mark_triggered),
            out_md=Path(args.out_md) if args.out_md else None,
        )
        print(json.dumps(out, indent=2, default=str))
        return 0
    return 1


def cmd_open_picks(args: argparse.Namespace) -> int:
    """Open recorded picks made before --date, longest-unchecked first (for the daily open-picks news check)."""
    picks = SignalLedger().open_picks(_parse_date(args.date).isoformat(), args.limit)
    print(json.dumps({"run_date": _parse_date(args.date).isoformat(), "open_picks": picks}, indent=2, default=str))
    return 0


def cmd_mark_picks_checked(args: argparse.Namespace) -> int:
    ids = [int(x) for x in str(args.ids).split(",") if x.strip()]
    if ids:
        SignalLedger().mark_picks_checked(ids, _parse_date(args.date).isoformat())
    print(json.dumps({"marked": len(ids)}))
    return 0


def cmd_mark_closes_reported(args: argparse.Namespace) -> int:
    """After a brief is published: mark the closes it carried so the next brief does not repeat them as news."""
    payload = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    acc = payload.get("previous_day_accuracy") or {}
    closed = list(acc.get("closed_since_last_brief", [])) + [
        it for it in acc.get("items", []) if str(it.get("verdict") or "PENDING").upper() != "PENDING"]
    ids = [int(c["signal_id"]) for c in closed if c.get("signal_id") is not None]
    if ids:
        SignalLedger().mark_closes_reported(ids, _parse_date(args.date).isoformat())
    print(json.dumps({"marked": len(ids)}))
    return 0


def _runs_path() -> Path:
    return DATA_DIR / RUNS_PATH_NAME


def cmd_log_run(args: argparse.Namespace) -> int:
    """Write (or replace) this run date's line in data/runs.jsonl, which the self-check and the page status read."""
    from src import selfcheck

    cfg = load_universe_config()
    run_date = _parse_date(args.date).isoformat()
    runner = getattr(args, "runner", None) or "antigravity-workflow"
    cost_usd = round(float(getattr(args, "cost_usd", 0.0) or 0.0), 6)
    line: dict[str, Any] = {
        "run_date": run_date, "outcome": args.outcome, "kind": "scheduled", "runner": runner,
        "finished": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "universe": args.universe, "with_bars": args.with_bars, "candidates": args.candidates_count,
        "cards": args.cards, "calls": args.calls, "cost_usd": cost_usd, "grade_ok": not args.grade_failed,
        "setup_hash": compute_setup_hash(cfg.llm_model), "model_id": args.model_id or cfg.llm_model,
    }
    for attr in ("input_tokens", "output_tokens", "cached_tokens"):
        val = getattr(args, attr, None)
        if val is not None:
            line[attr] = int(val)
    if args.critic_skipped:
        line["critic_skipped"] = True
    if args.note:
        line["note"] = args.note
    if args.failed_step:
        line["failed_step"] = args.failed_step
    path = _runs_path()
    kept = [r for r in selfcheck.read_jsonl(path)
            if not (r.get("run_date") == run_date and r.get("runner") == runner)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in kept + [line]), encoding="utf-8")
    print(json.dumps(line))
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    """Read-only check of the run record, freshness, funnel and grading; exit 1 when any check fails."""
    from zoneinfo import ZoneInfo

    from src import selfcheck

    cfg = load_universe_config()
    now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    checks = selfcheck.evaluate(now_et, selfcheck.read_jsonl(_runs_path()), [], cfg, ledger=SignalLedger(),
                                include=(1, 2, 3, 6, 7, 8))
    for c in checks:
        print(c.line())
    return 1 if any(c.status == "FAIL" for c in checks) else 0


def _page_ctx(run_date: str, banners: list[str]) -> dict[str, Any] | None:
    """The page context the fork's driver builds (self-check failures, current-setup scorecard, status line and the
    last 10 weekdays), from data/runs.jsonl. None when there is no run record yet."""
    from zoneinfo import ZoneInfo

    from src import selfcheck

    runs = selfcheck.read_jsonl(_runs_path())
    if not runs and not banners:
        return None
    cfg = load_universe_config()
    ledger = SignalLedger()
    now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    checks = selfcheck.evaluate(now_et, runs, [], cfg, ledger=ledger, include=(1, 2, 3, 6, 7, 8)) if runs else []
    line = next((r for r in reversed(runs) if r.get("run_date") == run_date), None) or {}
    setup_hash = line.get("setup_hash") or compute_setup_hash(cfg.llm_model)
    try:
        scorecard = ledger.get_scorecard(dt.date.fromisoformat(run_date), cfg=cfg, setup_hash=setup_hash,
                                         model_id=line.get("model_id") or cfg.llm_model)
    except Exception:  # a broken scorecard must not stop the page
        scorecard = None
    wb = line.get("with_bars")
    status_line = (f"{f'{wb:,}' if isinstance(wb, int) else 'n/a'} stocks priced -> {line.get('candidates', 'n/a')} "
                   f"passed the screen -> {line.get('cards', 'n/a')} written up · setup {setup_hash} · "
                   f"{line.get('model_id') or cfg.llm_model}")
    return {
        "banners": banners, "only_banner": False, "scorecard": scorecard,
        "checks": [c.text for c in checks if c.status == "FAIL"],
        "status": {"line": status_line, "days": selfcheck.weekday_words(runs, selfcheck.expected_day(now_et), 10)},
        "run_date": run_date,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="equity-pulse", description="Daily Long/Short US Equity Research CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_grade = sub.add_parser("grade-ledger", help="Grade open/historical signals and output the scorecard")
    p_grade.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_grade.set_defaults(func=cmd_grade_ledger)

    p_ingest = sub.add_parser("ingest", help="Ingest OHLCV, options chains/flow, SEC EDGAR, FINRA Reg SHO, and optional macro feeds")
    p_ingest.add_argument("--date", default=None, help="Run date YYYY-MM-DD (default: today)")
    p_ingest.add_argument("--smoke", action="store_true", help="Fast smoke ingestion on 13-ticker sample universe")
    p_ingest.add_argument("--tickers", default=None, help="Comma-separated ticker override")
    p_ingest.add_argument("--max-universe", type=int, default=0, help="Optional cap on Pass-1 universe size (0 = all US equities)")
    p_ingest.add_argument("--max-enrich", type=int, default=0, help="Optional cap on Pass-2 SEC enrichment count (default: universe.yaml)")
    p_ingest.add_argument("--skip-options", action="store_true", help="Skip yfinance options-chain ingestion")
    p_ingest.add_argument("--skip-ats", action="store_true", help="Skip FINRA weekly ATS dark-pool ingestion")
    p_ingest.add_argument("--skip-etfs", action="store_true", help="Skip Bucket 4 ETF & multi-asset sleeve ingestion")
    p_ingest.add_argument("--etf-only", action="store_true", help="Ingest only the Bucket 4 ETF & multi-asset sleeve + SPY/IWM")
    p_ingest.add_argument("--no-ohlcv-cache", action="store_true", help="Bypass incremental local OHLCV bar store and force fresh 1y download")
    p_ingest.add_argument("--pass2-budget-sec", type=float, default=0,
                          help="Seconds for per-ticker enrichment before the lowest-ranked are dropped (default: universe.yaml)")
    p_ingest.set_defaults(func=cmd_ingest)

    p_screen = sub.add_parser("screen", help="Run Stage 1 deterministic 3-bucket screener")
    p_screen.add_argument("--date", default=None, help="Run date YYYY-MM-DD (default: today)")
    p_screen.add_argument("--write-sample-report", action="store_true", help="Also write a deterministic sample report to reports/")
    p_screen.set_defaults(func=cmd_screen)

    p_val = sub.add_parser("validate-report", help="Run deterministic fact & R:R validator on a report")
    p_val.add_argument("--report", required=True, help="Path to reports/YYYY-MM-DD.md")
    p_val.add_argument("--candidates", required=True, help="Path to data/candidates_YYYY-MM-DD.json")
    p_val.set_defaults(func=cmd_validate_report)

    p_rec = sub.add_parser("record-ledger", help="Validate report and record surviving signals into SQLite ledger")
    p_rec.add_argument("--report", required=True, help="Path to reports/YYYY-MM-DD.md")
    p_rec.add_argument("--candidates", required=True, help="Path to data/candidates_YYYY-MM-DD.json")
    p_rec.add_argument("--date", default=None, help="Run date YYYY-MM-DD (default: today)")
    p_rec.add_argument("--model-id", default=None, help="Exact model ID the critic call reported (default: the alias)")
    p_rec.add_argument("--setup-hash", default=None, help="Setup hash the driver computed (default: computed here)")
    p_rec.set_defaults(func=cmd_record_ledger)

    p_not = sub.add_parser("notify", help="Format and dispatch mobile push digest")
    p_not.add_argument("--report", required=True, help="Path to reports/YYYY-MM-DD.md")
    p_not.add_argument("--portfolio", default=None, help="Optional path to data/portfolio_YYYY-MM-DD.json for covered-call alerts")
    p_not.add_argument("--dry-run", action="store_true", help="Print digest without sending network requests")
    p_not.set_defaults(func=cmd_notify)

    p_cc = sub.add_parser(
        "check-covered-calls",
        help="Check live covered-call timing on 100+ share holdings and notify when ADVANTAGEOUS_NOW",
    )
    p_cc.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_cc.add_argument("--positions", default=None, help="Path to brokerage positions CSV (default: data/positions.csv)")
    p_cc.add_argument("--orders", default=None, help="Optional path to open/filled orders CSV (default: data/orders.csv if present)")
    p_cc.add_argument("--core-min", type=float, default=1000.0, help="Minimum market value ($) for core holdings (default: 1000)")
    p_cc.add_argument("--tax-advantaged", action="store_true", help="Mark as IRA/401k (skip taxable tax-loss harvest hold-off)")
    p_cc.add_argument("--require-pre-earnings", action="store_true", help="Alert only when contract expires before earnings")
    p_cc.add_argument("--require-above-cost", action="store_true", help="Alert only when call strike is at or above average cost")
    p_cc.add_argument("--state-file", default=None, help="Deduplication state JSON path (default: data/covered_call_alerts_state.json)")
    p_cc.add_argument("--save-portfolio", action="store_true", help="Also refresh data/portfolio_YYYY-MM-DD.json with live quotes")
    p_cc.add_argument("--force", action="store_true", help="Send alerts even if already notified today")
    p_cc.add_argument("--dry-run", action="store_true", help="Format alerts without sending network requests")
    p_cc.set_defaults(func=cmd_check_covered_calls)

    p_html = sub.add_parser("render-html", help="Render daily Markdown report into a graphic HTML web dashboard")
    p_html.add_argument("--report", required=True, help="Path to reports/YYYY-MM-DD.md")
    p_html.add_argument("--candidates", default=None, help="Optional path to data/candidates_YYYY-MM-DD.json")
    p_html.add_argument("--portfolio", default=None, help="Optional path to data/portfolio_YYYY-MM-DD.json")
    p_html.add_argument("--output-dir", default=None, help="Output directory (default: same folder as report)")
    p_html.set_defaults(func=cmd_render_html)
    p_html.add_argument("--banner", action="append", default=[], help="Banner sentence shown at the top (repeatable)")
    p_html.add_argument("--no-status", action="store_true", help="Skip the self-check strip and status line")

    p_tos = sub.add_parser("export-tos", help="Export thinkorswim watchlist CSV and thinkScript chart levels study")
    p_tos.add_argument("--report", required=True, help="Path to reports/YYYY-MM-DD.md")
    p_tos.add_argument("--candidates", default=None, help="Optional path to data/candidates_YYYY-MM-DD.json")
    p_tos.add_argument("--portfolio", default=None, help="Optional path to data/portfolio_YYYY-MM-DD.json")
    p_tos.add_argument("--output-dir", default=None, help="Output directory (default: same folder as report)")
    p_tos.set_defaults(func=cmd_export_tos)

    p_port = sub.add_parser("analyze-portfolio", help="Analyze brokerage positions CSV with live market/options/tax diagnostics")
    p_port.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_port.add_argument("--positions", default=None, help="Path to brokerage positions CSV (default: data/positions.csv)")
    p_port.add_argument("--orders", default=None, help="Optional path to brokerage open/filled orders CSV (default: data/orders.csv if present)")
    p_port.add_argument("--candidates", default=None, help="Optional path to data/candidates_YYYY-MM-DD.json for screen overlaps")
    p_port.add_argument("--core-min", type=float, default=1000.0, help="Minimum market value ($) for deep core review (default: 1000)")
    p_port.add_argument("--tax-advantaged", action="store_true", help="Mark as IRA/401k (skip taxable tax-loss harvesting flags)")
    p_port.add_argument("--no-refresh", action="store_true", help="Skip live yfinance price fetch (use CSV prices only)")
    p_port.add_argument("--skip-options", action="store_true", help="Skip yfinance options chain/flow fetch on 100+ share lots")
    p_port.add_argument("--no-cache", action="store_true", help="Do not read today's market_cache.db")
    p_port.add_argument("--output", default=None, help="Output JSON path (default: data/portfolio_YYYY-MM-DD.json)")
    p_port.add_argument("--write-markdown", default=None, help="Optional path to write deterministic fallback Markdown")
    p_port.set_defaults(func=cmd_analyze_portfolio)

    p_enr = sub.add_parser("enrich", help="Add industry/small-cap fund comparison, peer valuation, and Lazy Prices diff")
    p_enr.add_argument("--candidates", required=True, help="Path to data/candidates_YYYY-MM-DD.json")
    p_enr.add_argument("--only-if-missing", action="store_true", help="Skip when the file is already enriched")
    p_enr.add_argument("--skip-lazy-prices", action="store_true", help="Skip SEC 10-Q/10-K Lazy Prices text diffing")
    p_enr.add_argument("--budget-sec", type=float, default=0, help="Stop enriching after this many seconds (0 = no limit)")
    p_enr.set_defaults(func=cmd_enrich)

    p_pg = sub.add_parser("portfolio-guard", help="Annotate candidates with portfolio overlap and 1%-risk sizing ceilings")
    p_pg.add_argument("--candidates", required=True, help="Path to data/candidates_YYYY-MM-DD.json")
    p_pg.add_argument("--portfolio", default=None, help="Optional path to data/portfolio_YYYY-MM-DD.json")
    p_pg.add_argument("--max-risk-pct", type=float, default=0.01, help="Illustrative risk budget per setup (default 0.01)")
    p_pg.add_argument("--max-position-pct", type=float, default=0.10, help="Illustrative single-position cap (default 0.10)")
    p_pg.add_argument("--max-sector-pct", type=float, default=0.25, help="Correlated sector warning cap (default 0.25)")
    p_pg.set_defaults(func=cmd_portfolio_guard)

    p_sa = sub.add_parser("schwab-auth", help="Run read-only Charles Schwab OAuth 2.0 login and store tokens locally")
    p_sa.add_argument("--print-url-only", action="store_true", help="Print the Schwab OAuth authorize URL and exit")
    p_sa.add_argument("--open-browser", action="store_true", help="Automatically open the Schwab OAuth URL in your default browser")
    p_sa.add_argument("--callback-response", default=None, help="Full redirect URL or authorization code (non-interactive)")
    p_sa.set_defaults(func=cmd_schwab_auth)

    p_sr = sub.add_parser("schwab-reauth-check", help="Check 7-day Schwab refresh token expiry and prompt/notify before expiration")
    p_sr.add_argument("--warn-hours", type=float, default=36.0, help="Hours before 7-day expiry to trigger re-auth reminder (default 36)")
    p_sr.add_argument("--open-browser", action="store_true", help="Open browser and prompt for redirect URL when re-auth is due")
    p_sr.add_argument("--notify", action="store_true", help="Send deduplicated push/email alert when re-auth is due")
    p_sr.add_argument("--dry-run", action="store_true", help="Format alert without sending network push/email")
    p_sr.add_argument("--force", action="store_true", help="Trigger even if token still has > warn-hours remaining")
    p_sr.add_argument("--out-md", default=None, help="Optional Markdown file path to write brief reminder bullet when due")
    p_sr.set_defaults(func=cmd_schwab_reauth_check)

    p_ss = sub.add_parser("schwab-status", help="Inspect Charles Schwab OAuth token expiry and optional live test quote")
    p_ss.add_argument("--test-quote", default=None, help="Optional ticker symbol (e.g. SPY) to verify live read-only quotes")
    p_ss.set_defaults(func=cmd_schwab_status)

    p_sy = sub.add_parser("schwab-sync", help="Sync read-only Schwab positions and open orders into local CSVs")
    p_sy.add_argument("--account-hash", default=None, help="Optional encrypted Schwab account hash (default: all linked)")
    p_sy.add_argument("--positions", default=None, help="Output CSV path (default: data/positions.csv)")
    p_sy.add_argument("--orders", default=None, help="Output CSV path (default: data/orders.csv)")
    p_sy.set_defaults(func=cmd_schwab_sync)

    p_ci = sub.add_parser("check-intraday", help="Check live Schwab quotes against today's setup Entry Zones, Stops, and Targets")
    p_ci.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: report date)")
    p_ci.add_argument("--report", default=None, help="Path to reports/YYYY-MM-DD.md (default: newest report)")
    p_ci.add_argument("--candidates", default=None, help="Optional path to data/candidates_YYYY-MM-DD.json")
    p_ci.add_argument("--state-file", default=None, help="Deduplication JSON path (default: data/intraday_alerts_state.json)")
    p_ci.add_argument("--force", action="store_true", help="Notify even if already alerted today")
    p_ci.add_argument("--dry-run", action="store_true", help="Format alerts without sending push/email notifications")
    p_ci.set_defaults(func=cmd_check_intraday)

    p_cd = sub.add_parser("cloud-daily", help="Run full headless cloud multi-agent daily scan + Discord/mobile push")
    p_cd.add_argument("--date", default=None, help="Run date YYYY-MM-DD (default: today)")
    p_cd.add_argument("--smoke", action="store_true", help="Fast smoke run on sample tickers")
    p_cd.add_argument("--tickers", default=None, help="Optional comma-separated ticker override")
    p_cd.add_argument("--max-writeups", type=int, default=18, help="Max candidates analyzed by LLM (default 18)")
    p_cd.add_argument("--max-workers", type=int, default=4, help="Parallel LLM analyst workers (default 4)")
    p_cd.add_argument("--dry-run", action="store_true", help="Format mobile push without sending network webhooks")
    p_cd.set_defaults(func=cmd_cloud_daily)

    p_sh = sub.add_parser("record-shadow", help="Record every screen candidate as a screen-alone baseline row")
    p_sh.add_argument("--candidates", required=True)
    p_sh.add_argument("--date", default=None)
    p_sh.set_defaults(func=cmd_record_shadow)

    p_rep = sub.add_parser("repair-report", help="Rewrite level lines from data, flag unmatched figures, cut failing cards")
    p_rep.add_argument("--report", required=True)
    p_rep.add_argument("--candidates", required=True)
    p_rep.add_argument("--rejected", action="append", default=[],
                       help="Extra line for Rejected / Filtered Candidates (repeatable; skipped if its ticker is already in the report)")
    p_rep.add_argument("--open-picks-file", default=None, help="Markdown file with the open-picks news check")
    p_rep.add_argument("--portfolio-file", default=None, help="Markdown file with the portfolio action plan")
    p_rep.add_argument("--assessment-file", default=None, help="Markdown file with the milestone performance assessment")
    p_rep.add_argument("--reminders-file", default=None, help="Markdown file with due scheduled reminders")
    p_rep.set_defaults(func=cmd_repair_report)

    p_rem = sub.add_parser("reminders", help="Add, list, or check due scheduled position reminders")
    p_rem.add_argument("--file", default=None, help="Path to reminders JSON (default: data/reminders.json)")
    rem_sub = p_rem.add_subparsers(dest="reminders_action", required=True)

    p_rem_list = rem_sub.add_parser("list", help="List scheduled reminders")
    p_rem_list.set_defaults(func=cmd_reminders)

    p_rem_add = rem_sub.add_parser("add", help="Add or update a scheduled reminder")
    p_rem_add.add_argument("--symbol", default=None, help="Optional ticker symbol (e.g., GENC)")
    p_rem_add.add_argument("--date", required=True, help="Trigger date YYYY-MM-DD")
    p_rem_add.add_argument("--event-date", default=None, help="Optional catalyst/earnings date YYYY-MM-DD")
    p_rem_add.add_argument("--title", required=True, help="Short reminder title")
    p_rem_add.add_argument("--note", required=True, help="Context and corrective-action checklist")
    p_rem_add.add_argument("--id", default=None, help="Optional stable reminder id")
    p_rem_add.add_argument("--always", action="store_true", help="Fire even if symbol is no longer held")
    p_rem_add.set_defaults(func=cmd_reminders)

    p_rem_chk = rem_sub.add_parser("check-due", help="Evaluate due reminders against latest portfolio snapshot")
    p_rem_chk.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_rem_chk.add_argument("--portfolio", default=None, help="Optional path to data/portfolio_YYYY-MM-DD.json")
    p_rem_chk.add_argument("--out-md", default=None, help="Optional path to write embeddable Markdown section")
    p_rem_chk.add_argument("--mark-triggered", action="store_true", help="Mark evaluated due reminders as triggered")
    p_rem_chk.set_defaults(func=cmd_reminders)

    p_as = sub.add_parser("assess-performance", help="Run since-inception performance assessment on hard-coded checkpoints or 20/10 milestone")
    p_as.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_as.add_argument("--if-due", action="store_true", help="Run only if a hard-coded checkpoint date or 20/10 milestone is due")
    p_as.add_argument("--force", action="store_true", help="Force an on-demand assessment run (does not mark future dates done)")
    p_as.add_argument("--out-md", default=None, help="Optional path for embeddable Markdown section (no H1 header)")
    p_as.add_argument("--out-json", default=None, help="Optional output JSON path")
    p_as.set_defaults(func=cmd_assess_performance)

    p_fa = sub.add_parser("factor-attribution", help="Run local read-only factor attribution over signal_ledger.db")
    p_fa.add_argument("--format", choices=["json", "md"], default="md", help="Output format (md or json)")
    p_fa.add_argument("--min-samples", type=int, default=3, help="Minimum closed picks per cohort for recommendations")
    p_fa.add_argument("--shadow", action="store_true", help="Analyze shadow_signals instead of live signals")
    p_fa.set_defaults(func=cmd_factor_attribution)

    p_ssync = sub.add_parser("state-sync", help="Pull, pack, upload, or push authoritative public research DBs via GitHub Releases")
    p_ssync.add_argument("action", choices=["pull", "push", "pack", "upload-dir"], help="Action to run")
    p_ssync.add_argument("--repo", default=None, help="GitHub owner/repo override (default: GITHUB_REPOSITORY or git origin)")
    p_ssync.add_argument("--tag", default="ep-state-latest", help="Release tag (default: ep-state-latest)")
    p_ssync.add_argument("--data-dir", default=None, help="Local data directory override (default: equity-pulse/data)")
    p_ssync.add_argument("--bundle-dir", default=None, help="Directory for packed .tar.gz bundles (pack / upload-dir)")
    p_ssync.add_argument("--skip-ohlcv", action="store_true", help="Skip ohlcv_bars.db bundle")
    p_ssync.add_argument("--weekly-backup", action="store_true", help="Also publish weekly backup release tag (push / upload-dir)")
    p_ssync.add_argument("--date", default=None, help="As-of date YYYY-MM-DD for weekly backup tag")
    p_ssync.set_defaults(func=cmd_state_sync)

    p_wd = sub.add_parser("watchdog", help="Run Smart Budget Watchdog & Self-Improvement observer/auto-Draft-PR agent")
    p_wd.add_argument("--date", default=None, help="As-of date YYYY-MM-DD (default: today)")
    p_wd.add_argument("--mode", choices=["smart", "observe-only"], default="smart")
    p_wd.add_argument("--allow-pr", action="store_true", help="Allow opening verified Draft PRs on watchdog/* branches")
    p_wd.add_argument("--dry-run", action="store_true", help="Skip GitHub writes and Discord alerts")
    p_wd.add_argument("--repo", default=None, help="GitHub owner/repo override")
    p_wd.set_defaults(func=cmd_watchdog)

    p_op = sub.add_parser("open-picks", help="List open recorded picks for the daily news check (JSON)")
    p_op.add_argument("--date", default=None)
    p_op.add_argument("--limit", type=int, default=30)
    p_op.set_defaults(func=cmd_open_picks)

    p_mpc = sub.add_parser("mark-picks-checked", help="Record that open picks were news-checked")
    p_mpc.add_argument("--ids", required=True, help="Comma-separated signal ids")
    p_mpc.add_argument("--date", default=None)
    p_mpc.set_defaults(func=cmd_mark_picks_checked)

    p_mcr = sub.add_parser("mark-closes-reported", help="Mark the closes a published brief carried")
    p_mcr.add_argument("--candidates", required=True)
    p_mcr.add_argument("--date", default=None)
    p_mcr.set_defaults(func=cmd_mark_closes_reported)

    p_log = sub.add_parser("log-run", help="Write this run's line in data/runs.jsonl")
    p_log.add_argument("--date", default=None)
    p_log.add_argument("--outcome", required=True,
                       choices=["brief", "screen_empty", "all_rejected", "outage", "error", "failed_checks", "market_closed"])
    p_log.add_argument("--universe", type=int, default=None)
    p_log.add_argument("--with-bars", type=int, default=None)
    p_log.add_argument("--candidates-count", type=int, default=0)
    p_log.add_argument("--cards", type=int, default=0)
    p_log.add_argument("--calls", type=int, default=0)
    p_log.add_argument("--runner", default="antigravity-workflow")
    p_log.add_argument("--cost-usd", type=float, default=0.0)
    p_log.add_argument("--input-tokens", type=int, default=None)
    p_log.add_argument("--output-tokens", type=int, default=None)
    p_log.add_argument("--cached-tokens", type=int, default=None)
    p_log.add_argument("--model-id", default=None)
    p_log.add_argument("--critic-skipped", action="store_true")
    p_log.add_argument("--grade-failed", action="store_true")
    p_log.add_argument("--failed-step", default=None)
    p_log.add_argument("--note", default=None)
    p_log.set_defaults(func=cmd_log_run)

    p_chk = sub.add_parser("selfcheck", help="Read-only pipeline self-check (exit 1 on any FAIL)")
    p_chk.set_defaults(func=cmd_selfcheck)

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_system_tls()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
