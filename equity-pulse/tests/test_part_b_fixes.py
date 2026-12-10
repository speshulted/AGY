"""Fork Part B bugs fixed 2026-12-10: structure-anchored levels, 8-K 2.02 sign, FTD download, SEC client, FINRA
error counts, cache retention, Stooq browser check, secrets kept out of printed errors. No network."""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from pathlib import Path

import pytest

from src.ingest import finra_short, market_data, sec_edgar
from src.screener.levels import build_levels


# ---- 1. levels ------------------------------------------------------------------------------------------------

def test_risk_is_capped_and_unreachable_target_is_rejected() -> None:
    # Post-crash: ATR is huge next to the price. Old builder (10 Dec card): ref 13.05, target 21.62 (+66% in 2-8 weeks).
    lv = build_levels("LONG", 13.05, raw_risk=4.0, bucket=2, market={})
    assert lv["risk_capped"] and lv["stop_price"] >= round(13.05 * 0.85, 2) - 0.01
    assert lv["target_price"] <= 13.05 * 1.35 + 0.01  # inside the 2-8 week reach
    # In 1-5 days the same capped risk needs a 30% move: out of reach, so no setup.
    assert build_levels("LONG", 13.05, raw_risk=4.0, bucket=1, market={}) is None


def test_target_anchors_to_structure_so_rr_varies() -> None:
    market = {"high_20d": 106.0, "high_55d": 118.0, "high_52w": 125.0, "low_20d": 95.0}
    lv = build_levels("LONG", 100.0, raw_risk=5.0, bucket=1, market=market)
    assert lv is not None
    # nearest level clearing 2.0 x 5: the 20-day measured move (100 + 106 - 95), not a fixed 2.2x multiple
    assert lv["target_price"] == 111.0 and lv["target_basis"] == "measured_move_20d"
    assert lv["reward_risk_ratio"] == pytest.approx(2.2)
    lv2 = build_levels("LONG", 100.0, raw_risk=5.0, bucket=1, market={"high_55d": 114.0})
    assert lv2["target_basis"] == "high_55d" and lv2["reward_risk_ratio"] == pytest.approx(2.8)
    assert lv["stop_price"] == 95.0


def test_minimum_target_used_when_no_structure_clears_it() -> None:
    lv = build_levels("LONG", 100.0, raw_risk=4.0, bucket=1, market={"high_52w": 103.0})
    assert lv["target_basis"] == "minimum" and lv["target_price"] == 108.0 and lv["reward_risk_ratio"] == 2.0


def test_short_target_never_floors() -> None:
    assert build_levels("SHORT", 1.0, raw_risk=0.15, bucket=3, market={}, max_target_move=0.95) is not None
    # a short needing a target at or below 10% of the price is rejected, never written as $0.01
    assert build_levels("SHORT", 1.0, raw_risk=0.15, bucket=3, market={}, min_rr=6.5, max_target_move=0.99) is None


def test_every_built_level_set_meets_the_minimum_rr() -> None:
    for close in (2.5, 13.0, 48.0, 310.0):
        for raw in (0.01 * close, 0.05 * close, 0.4 * close):
            for d in ("LONG", "SHORT"):
                lv = build_levels(d, close, raw, 1, {"high_20d": close * 1.3, "low_20d": close * 0.7})
                if lv:
                    mid = (lv["entry_low"] + lv["entry_high"]) / 2
                    risk = abs(mid - lv["stop_price"])
                    reward = abs(lv["target_price"] - mid)
                    assert reward / risk >= 1.95


# ---- 3. 8-K 2.02 signed by the price reaction after the filing ---------------------------------------------

def _b1_record(gap: float, items: list[str], reaction: float | None = None) -> dict:
    close = 50.0
    ev = {"filing_date": "2026-12-09", "items": items, "sentiment": sec_edgar.classify_8k_items(items)}
    if reaction is not None:  # what ingest's sign_events_by_reaction writes
        ev.update(sentiment="POSITIVE" if reaction >= 0.03 else ("NEGATIVE" if reaction <= -0.03 else "NEUTRAL"),
                  reaction_return=reaction, signed_by="reaction")
    return {
        "ticker": "TEST",
        "market": {"close": close, "sma50": 45.0 if gap > 0 else 55.0, "sma200": 40.0 if gap > 0 else 60.0,
                   "high_20d": 48.0, "high_55d": 49.0, "low_20d": 52.0, "low_50d": 53.0, "rvol_20d": 3.0,
                   "gap_pct": gap, "atr14": 1.5, "atr_extension": 1.0, "market_cap": 2e9, "high_52w": 70.0,
                   "low_52w": 20.0},
        "sec": {"eight_k_events": [ev]},
    }


def test_earnings_8k_with_rise_after_filing_is_a_long_catalyst() -> None:
    from src.config import load_universe_config
    from src.screener.bucket_breakouts import score_bucket_1

    rec = _b1_record(0.06, ["2.02", "9.01"], reaction=0.062)
    rec["market"]["high_20d"] = rec["market"]["high_55d"] = 55.0  # no price breakout: only the gap can trigger
    out = score_bucket_1(rec, load_universe_config())
    assert any("the stock rose 6.2% on" in " ".join(c["reasons"]) for c in out if c["direction"] == "LONG")
    # not yet signed (no session since the filing): no catalyst from it
    rec2 = _b1_record(0.06, ["2.02", "9.01"])
    rec2["market"]["high_20d"] = rec2["market"]["high_55d"] = 55.0
    assert not [c for c in score_bucket_1(rec2, load_universe_config()) if c["direction"] == "LONG"]


def test_earnings_8k_with_fall_after_filing_is_a_short_catalyst_not_a_long() -> None:
    from src.config import load_universe_config
    from src.screener.bucket_breakouts import score_bucket_1

    out = score_bucket_1(_b1_record(-0.07, ["2.02"], reaction=-0.074), load_universe_config())
    assert not [c for c in out if c["direction"] == "LONG"]
    shorts = [c for c in out if c["direction"] == "SHORT"]
    assert shorts and any("the stock fell 7.4% on" in r for r in shorts[0]["reasons"])


# ---- 2. fails-to-deliver ---------------------------------------------------------------------------------------

def test_ftd_periods_skip_unpublished_halves() -> None:
    assert finra_short._ftd_periods(dt.date(2026, 12, 10), 2)[:2] == [("202611", "b"), ("202611", "a")]
    assert finra_short._ftd_periods(dt.date(2026, 1, 20), 2)[:2] == [("202601", "a"), ("202512", "b")]


class _Resp:
    def __init__(self, status: int, content: bytes = b"", text: str = "", headers: dict | None = None):
        self.status_code, self.content, self.text, self.headers = status, content, text, headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} for url https://example/bot123:SECRET/x")

    def json(self):
        return {"0": {"ticker": "AAA", "cik_str": 1}}


def _ftd_zip(rows: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("cnsfails202611a.txt", "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\n" + rows)
    return buf.getvalue()


def test_ftd_download_feeds_the_spike_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = "".join(f"202611{d:02d}|X|SQZ|{q}|SQUEEZE CO|5.00\n" for d, q in ((2, 1000), (3, 1200), (4, 90000)))
    calls = []

    def fake_get(self, url, timeout=None):
        calls.append(url)
        return _Resp(200, _ftd_zip(rows)) if url.endswith("202611a.zip") else _Resp(404)

    monkeypatch.setattr(finra_short.requests.Session, "get", fake_get)
    report: dict = {}
    ftd = finra_short.fetch_recent_sec_ftd(dt.date(2026, 12, 10), periods=1, report=report)
    assert report["ftd_periods_loaded"] == ["202611a"] and "SQZ" in ftd
    summary = finra_short.summarize_short_trends([], "SQZ", ftd_records=ftd["SQZ"], float_shares=50_000_000)
    assert summary["ftd_spike"] is True and summary["latest_ftd_shares"] == 90000


# ---- 5. FINRA failures counted ---------------------------------------------------------------------------------

def test_finra_failures_are_counted_not_swallowed(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def fake_get(self, url, timeout=None):
        if url.endswith("20261210.txt"):
            raise ConnectionError("boom")
        if url.endswith("20261209.txt"):
            return _Resp(500)
        return _Resp(403)

    monkeypatch.setattr(finra_short.requests.Session, "get", fake_get)
    report: dict = {}
    maps = finra_short.fetch_recent_finra_regsho(dt.date(2026, 12, 10), lookback_trading_days=2, report=report)
    assert maps == [] and report["finra_days_failed"] == 2 and report["finra_days_missing"] > 0
    assert "warning: FINRA short volume" in capsys.readouterr().err


# ---- 4. SEC client -------------------------------------------------------------------------------------------

def test_sec_retries_once_on_429_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    seq = [_Resp(429, headers={"Retry-After": "0"}), _Resp(200)]
    client = sec_edgar.SecEdgarClient(user_agent="Test test@example.org")
    monkeypatch.setattr(client.session, "get", lambda url, timeout=None: seq.pop(0))
    monkeypatch.setattr(sec_edgar.time, "sleep", lambda s: None)
    assert client._get("https://data.sec.gov/x").status_code == 200 and not seq


def test_sec_stops_after_repeated_403(monkeypatch: pytest.MonkeyPatch) -> None:
    client = sec_edgar.SecEdgarClient(user_agent="Test test@example.org")
    n = {"calls": 0}

    def get(url, timeout=None):
        n["calls"] += 1
        return _Resp(403)

    monkeypatch.setattr(client.session, "get", get)
    for _ in range(3):
        with pytest.raises(Exception):
            client._get("https://data.sec.gov/x")
    with pytest.raises(sec_edgar.SecAccessBlocked):
        client._get("https://data.sec.gov/x")
    assert n["calls"] == 3


def test_ticker_map_failure_does_not_end_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    client = sec_edgar.SecEdgarClient(user_agent="Test test@example.org")
    monkeypatch.setattr(client.session, "get", lambda url, timeout=None: _Resp(500))
    assert client.get_ticker_cik_map() == {}


def test_fallback_user_agent_is_loud(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from src import config

    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert config.get_sec_user_agent() == config.FALLBACK_SEC_USER_AGENT
    assert "SEC_USER_AGENT is not set" in capsys.readouterr().err


# ---- 6. cache retention ----------------------------------------------------------------------------------------

def test_cache_prune_deletes_only_old_run_dates(tmp_path: Path) -> None:
    store = market_data.MarketCacheStore(tmp_path / "c.db")
    store.upsert_record("2026-09-01", "OLD", {"x": 1})
    store.upsert_record("2026-12-01", "NEW", {"x": 2})
    assert store.prune(45, today=dt.date(2026, 12, 10)) == 1
    assert store.load_records("2026-09-01") == {} and "NEW" in store.load_records("2026-12-01")


# ---- 7. Stooq browser check and secrets --------------------------------------------------------------------------

def test_stooq_browser_check_disables_the_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market_data, "_STOOQ_DISABLED", False)
    hits = {"n": 0}

    def get(url, timeout=None):
        hits["n"] += 1
        return _Resp(200, text="<html><script>challenge()</script></html>")

    monkeypatch.setattr(market_data.requests, "get", get)
    assert market_data.fetch_stooq_ohlcv("AAPL").empty
    assert market_data.fetch_stooq_ohlcv("MSFT").empty
    assert hits["n"] == 1  # never asked again in the same run


def test_telegram_token_is_redacted_from_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from src.notify import push

    report = tmp_path / "2026-12-10.md"
    report.write_text("# Brief\n\n## Plain-English Summary\nQuiet day.\n", encoding="utf-8")
    monkeypatch.setattr(push, "load_env", lambda: None)
    for k in ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "SMTP_HOST", "SMTP_TO"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(push.requests, "post", lambda *a, **k: _Resp(401))
    out = push.send_notifications(report)
    text = str(out)
    assert "SECRET" not in text and "telegram" in text
