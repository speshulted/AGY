"""Hermetic tests for Bucket 4 (ETF & Multi-Asset Rotation): scoring, safety caps, validation, ledger migration, HTML."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from src import cli
from src.config import load_universe_config
from src.ingest.market_data import MarketCacheStore
from src.ledger.store import SignalLedger
from src.render_html import render_report_html
from src.screener.bucket_etfs import passes_etf_filter, score_bucket_4
from src.validate import repair_report, validate_report_text


def _ohlc_series(start_price: float, end_price: float, n: int = 10) -> list[dict]:
    step = (end_price - start_price) / max(n - 1, 1)
    return [
        {"date": f"2026-12-{i + 1:02d}", "open": round(start_price + i * step, 2), "close": round(start_price + i * step, 2)}
        for i in range(n)
    ]


def _etf_record(
    ticker: str,
    cat: str,
    close: float,
    *,
    sma50: float,
    sma200: float,
    ema20: float,
    high_20d: float,
    low_20d: float,
    low_50d: float | None = None,
    high_55d: float | None = None,
    rvol: float = 1.6,
    atr14: float = 2.0,
    addv: float = 250_000_000.0,
    start_px: float | None = None,
) -> dict:
    return {
        "ticker": ticker,
        "asset_class": "ETF",
        "etf_category": cat,
        "is_leveraged_etf": cat == "tactical_leveraged",
        "market": {
            "as_of": "2026-12-18",
            "quote_type": "ETF",
            "close": close,
            "sma50": sma50,
            "sma200": sma200,
            "ema20": ema20,
            "high_20d": high_20d,
            "high_55d": high_55d or high_20d * 1.05,
            "low_20d": low_20d,
            "low_50d": low_50d or low_20d * 0.95,
            "high_52w": close * 1.25,
            "low_52w": close * 0.70,
            "rvol_20d": rvol,
            "atr14": atr14,
            "atr_extension": 1.0,
            "avg_dollar_vol_20d": addv,
            "prev_close_below_ema20": False,
            "recent_ohlc": _ohlc_series(start_px or close * 0.94, close),
        },
        "options_flow": {"has_options": False, "source": "test"},
    }


def test_config_loads_all_five_etf_categories() -> None:
    cfg = load_universe_config()
    assert cfg.etf_sleeve_enabled is True
    assert {
        "sector_thematic",
        "broad_international",
        "commodities_bonds_income",
        "spot_crypto",
        "tactical_leveraged",
    } <= set(cfg.etf_universe.keys())
    all_t = set(cfg.all_etf_tickers)
    assert {"XLK", "SPY", "GLD", "IAU", "PPLT", "GDX", "GDXJ", "TLT", "IBIT", "SQQQ", "TQQQ"} <= all_t
    assert not (all_t & cfg.do_not_trade)


def test_defensive_etf_rotation_in_choppy_regime_and_short_breakdown() -> None:
    cfg = load_universe_config()
    gld = _etf_record(
        "GLD", "commodities_bonds_income", close=250.0, sma50=240.0, sma200=225.0, ema20=246.0,
        high_20d=249.0, low_20d=238.0, atr14=3.0, start_px=240.0,
    )
    ok, _ = passes_etf_filter(gld, cfg)
    assert ok
    cands = score_bucket_4(gld, cfg, macro={"choppy_regime": True}, spy_return=-0.01)
    longs = [c for c in cands if c["direction"] == "LONG"]
    assert len(longs) == 1
    c = longs[0]
    assert c["bucket"] == 4 and c["horizon"] == "2-8w" and c["horizon_days"] == 40
    assert c["is_defensive_etf"] is True and c["reward_risk_ratio"] >= 2.0
    assert any("Defensive Rotation" in r for r in c["reasons"])

    arkk = _etf_record(
        "ARKK", "sector_thematic", close=48.0, sma50=55.0, sma200=58.0, ema20=52.0,
        high_20d=54.0, low_20d=49.0, low_50d=48.5, atr14=1.5, rvol=1.8, start_px=54.0,
    )
    s_cands = score_bucket_4(arkk, cfg, macro={"choppy_regime": True}, spy_return=0.01)
    shorts = [x for x in s_cands if x["direction"] == "SHORT"]
    assert len(shorts) == 1 and shorts[0]["bucket"] == 4 and shorts[0]["reward_risk_ratio"] >= 2.0


def test_leveraged_etf_strict_1_5d_horizon_decay_warning_and_never_shorted() -> None:
    cfg = load_universe_config()
    sqqq_up = _etf_record(
        "SQQQ", "tactical_leveraged", close=42.0, sma50=38.0, sma200=40.0, ema20=39.5,
        high_20d=41.0, low_20d=35.0, atr14=1.6, rvol=2.1, start_px=37.0,
    )
    cands = score_bucket_4(sqqq_up, cfg, macro={"choppy_regime": True}, spy_return=-0.02)
    assert len(cands) == 1
    c = cands[0]
    assert c["direction"] == "LONG" and c["horizon"] == "1-5d" and c["horizon_days"] == 5
    assert any("DAILY-RESET LEVERAGED/INVERSE ETF" in w for w in c["warnings"])

    # Leveraged ETF in downtrend must NEVER produce a SHORT card
    tqqq_down = _etf_record(
        "TQQQ", "tactical_leveraged", close=45.0, sma50=60.0, sma200=65.0, ema20=52.0,
        high_20d=58.0, low_20d=47.0, low_50d=46.0, atr14=2.5, rvol=2.5, start_px=58.0,
    )
    assert score_bucket_4(tqqq_down, cfg, macro={"choppy_regime": True}, spy_return=0.01) == []


def test_bucket_4_validates_repairs_migrates_legacy_ledger_and_renders_html(tmp_path: Path) -> None:
    cfg = load_universe_config()
    db_path = tmp_path / "legacy_ledger.db"

    # Build a legacy DB whose CHECK constraint only permits buckets (1, 2, 3) with one existing signal
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            ticker TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('LONG', 'SHORT')),
            bucket INTEGER NOT NULL CHECK(bucket IN (1, 2, 3)),
            ref_price REAL NOT NULL,
            entry_low REAL NOT NULL,
            entry_high REAL NOT NULL,
            stop_price REAL NOT NULL,
            target_price REAL NOT NULL,
            reward_risk_ratio REAL NOT NULL,
            conviction INTEGER,
            critic_reviewed INTEGER
        );
        INSERT INTO signals (run_date, ticker, direction, bucket, ref_price, entry_low, entry_high,
                             stop_price, target_price, reward_risk_ratio, conviction, critic_reviewed)
        VALUES ('2026-12-10', 'OLDCO', 'LONG', 1, 50.0, 49.5, 50.5, 47.0, 58.0, 2.5, 4, 1);
        """
    )
    conn.commit()
    conn.close()

    # Opening SignalLedger must transparently migrate CHECK to (1, 2, 3, 4) without losing OLDCO
    ledger = SignalLedger(db_path)
    c_post = sqlite3.connect(db_path)
    assert c_post.execute("SELECT ticker, conviction, critic_reviewed FROM signals WHERE ticker='OLDCO'").fetchone() == (
        "OLDCO", 4, 1
    )
    c_post.close()

    # Validate, repair, record, and render a Bucket 4 tactical leveraged card
    sqqq = _etf_record(
        "SQQQ", "tactical_leveraged", close=42.0, sma50=38.0, sma200=40.0, ema20=39.5,
        high_20d=41.0, low_20d=35.0, atr14=1.6, rvol=2.1, start_px=37.0,
    )
    cand = score_bucket_4(sqqq, cfg, macro={"choppy_regime": True}, spy_return=-0.02)[0]
    payload = {"run_date": "2026-12-18", "macro": {"choppy_regime": True}, "buckets": {"bucket_1": [], "bucket_2": [], "bucket_3": [], "bucket_4": [cand]}}
    raw_report = (
        "# Equity Pulse Daily Research Brief — 2026-12-18\n\n"
        "## Plain-English Summary\n- **Market Mood**: Choppy.\n\n"
        "## Investing Recommendations (Long)\n\n"
        "### [LONG] SQQQ — Bucket 4 (1-5d)\n"
        "- **Conviction**: 4/5 — Short-term momentum breakout in choppy tech tape.\n"
        "- **Plain-English Takeaway**: Tactical inverse fund breaking higher for a short 1 to 5 day hedge.\n"
        "- **Deterministic Drivers**: ETF Rotation; 20d breakout close\n"
        "- **Risk Flags**: DAILY-RESET LEVERAGED/INVERSE ETF (1-5d TACTICAL ONLY).\n"
        "- **How this fails (Invalidation)**: Exit on close below stop or at 5 trading days max.\n"
    )
    repaired, notes = repair_report(raw_report, payload, cfg)
    assert not notes["dropped"]
    res = validate_report_text(repaired, payload, cfg=cfg)
    assert res.ok, res.errors
    assert res.cards_checked == 1
    assert res.parsed_signals[0]["bucket"] == 4 and res.parsed_signals[0]["horizon_days"] == 5

    sig_id = ledger.record_signal({**res.parsed_signals[0], "run_date": "2026-12-18"}, cfg=cfg)
    assert sig_id > 1
    c_chk = sqlite3.connect(db_path)
    assert c_chk.execute("SELECT bucket, horizon_days FROM signals WHERE id = ?", (sig_id,)).fetchone() == (4, 5)
    c_chk.close()

    sc = ledger.get_scorecard(dt.date(2026, 12, 18), cfg=cfg)
    assert "bucket_4" in sc["buckets"]

    html = render_report_html(repaired, payload, ctx={"scorecard": sc, "run_date": "2026-12-18"})
    assert "Bucket 4" in html and "SQQQ" in html and "Bucket 4 · ETF &amp; Multi-Asset" in html
    assert "blocklist" not in html.lower()


def test_screen_caps_leveraged_etfs_to_one_per_side(monkeypatch, tmp_path: Path, capsys) -> None:
    cache = MarketCacheStore(tmp_path / "cache.db")
    ledger = SignalLedger(tmp_path / "ledger.db")
    run_date = "2026-12-18"
    cache.upsert_record(run_date, "__MACRO__", {"as_of": run_date, "choppy_regime": True, "spy_recent_return": -0.02})
    for sym, px in (("SQQQ", 42.0), ("SOXS", 30.0), ("SPXS", 15.0)):
        cache.upsert_record(
            run_date, sym,
            _etf_record(sym, "tactical_leveraged", close=px, sma50=px * 0.9, sma200=px * 0.95, ema20=px * 0.94,
                        high_20d=px * 0.97, low_20d=px * 0.85, atr14=px * 0.04, rvol=2.2, start_px=px * 0.88),
        )
    cache.upsert_record(
        run_date, "GLD",
        _etf_record("GLD", "commodities_bonds_income", close=250.0, sma50=240.0, sma200=225.0, ema20=246.0,
                    high_20d=249.0, low_20d=238.0, atr14=3.0, start_px=240.0),
    )

    monkeypatch.setattr(cli, "MarketCacheStore", lambda: cache)
    monkeypatch.setattr(cli, "SignalLedger", lambda: ledger)
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cli, "REPORTS_DIR", tmp_path)

    args = cli.build_parser().parse_args(["screen", "--date", run_date])
    assert cli.cmd_screen(args) == 0
    out = json.loads(capsys.readouterr().out)
    payload = json.loads(Path(out["candidates_path"]).read_text(encoding="utf-8"))
    b4 = payload["buckets"]["bucket_4"]
    lev = [c for c in b4 if c.get("is_leveraged_etf")]
    assert len(lev) == 1  # capped at 1 leveraged ETF per side
    assert any(c["ticker"] == "GLD" for c in b4)
