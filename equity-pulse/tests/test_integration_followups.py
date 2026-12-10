"""Follow-ups to the colleague integration (2026-12-10): SMTP secrets, SEC contact check, saved SEC ticker list,
8-K 2.02 / 8.01 signed by the reaction after the filing, fails-to-deliver cache and staleness, level distances on the
card. No network."""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from pathlib import Path

import pytest

from src import config
from src.ingest import finra_short, sec_edgar
from src.screener.levels import build_levels


class _Resp:
    def __init__(self, status: int, content: bytes = b"", payload: dict | None = None):
        self.status_code, self.content, self.headers = status, content, {}
        self._payload = payload if payload is not None else {"0": {"ticker": "AAA", "cik_str": 1}}
        self.text = ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        return self._payload


# ---- SMTP errors keep the password out ---------------------------------------------------------------------------

def test_smtp_error_text_hides_the_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from src.notify import push

    report = tmp_path / "2026-12-10.md"
    report.write_text("# Brief\n", encoding="utf-8")
    monkeypatch.setattr(push, "load_env", lambda: None)
    for k in ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("SMTP_TO", "me@example.org")
    monkeypatch.setenv("SMTP_PASS", "hunter2-SECRET")

    class BadSMTP:
        def __init__(self, *a, **k):
            raise OSError("login refused for password hunter2-SECRET")

    monkeypatch.setattr(push.smtplib, "SMTP", BadSMTP)
    out = push.send_notifications(report)
    assert out["errors"] and out["errors"][0].startswith("smtp:")
    assert "hunter2-SECRET" not in str(out)


# ---- SEC contact address ---------------------------------------------------------------------------------------

def test_placeholder_contact_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_env", lambda *a, **k: None)
    monkeypatch.setenv("SEC_USER_AGENT", "x (contact@example.com)")
    with pytest.raises(config.MissingSecUserAgent):
        config.require_sec_user_agent()
    monkeypatch.setenv("SEC_USER_AGENT", "Real Person real@person.org")
    assert config.require_sec_user_agent() == "Real Person real@person.org"


def test_missing_contact_address_stops_ingest(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from src import cli

    monkeypatch.setattr(config, "load_env", lambda *a, **k: None)  # never read the real .env
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: None)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    args = cli.build_parser().parse_args(["ingest", "--date", "2026-12-03", "--tickers", "AAA"])
    assert cli.cmd_ingest(args) == 1
    assert "SEC_USER_AGENT" in capsys.readouterr().err


def test_selfcheck_reports_the_contact_address(monkeypatch: pytest.MonkeyPatch) -> None:
    from src import selfcheck

    now = dt.datetime(2026, 12, 10, 9, 0, tzinfo=selfcheck.NY)
    cfg = config.load_universe_config()
    ok = selfcheck.evaluate(now, [], [], cfg, include=(11,))
    assert ok[0].status == "PASS" and "SEC contact address is set" in ok[0].text
    monkeypatch.setattr(config, "load_env", lambda *a, **k: None)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    bad = selfcheck.evaluate(now, [], [], cfg, include=(11,))
    assert bad[0].status == "FAIL" and "SEC_USER_AGENT" in bad[0].text


# ---- saved SEC ticker list ---------------------------------------------------------------------------------------

def test_saved_ticker_list_is_used_when_the_download_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                            capsys) -> None:
    path = tmp_path / "sec_ticker_map.json"
    good = sec_edgar.SecEdgarClient(user_agent="Test test@example.org", cik_cache_path=path)
    monkeypatch.setattr(good.session, "get", lambda url, timeout=None: _Resp(200))
    assert good.get_ticker_cik_map() == {"AAA": 1} and good.cik_map_source == "live" and path.exists()

    down = sec_edgar.SecEdgarClient(user_agent="Test test@example.org", cik_cache_path=path)
    monkeypatch.setattr(down.session, "get", lambda url, timeout=None: _Resp(500))
    assert down.get_ticker_cik_map() == {"AAA": 1}
    assert down.cik_map_source.startswith("saved copy")
    assert "using the copy saved" in capsys.readouterr().err


def test_no_ticker_list_marks_profiles_unknown_not_unfiled(monkeypatch: pytest.MonkeyPatch) -> None:
    client = sec_edgar.SecEdgarClient(user_agent="Test test@example.org")
    monkeypatch.setattr(client.session, "get", lambda url, timeout=None: _Resp(500))
    prof = client.fetch_ticker_sec_profile("AAA", dt.date(2026, 12, 10))
    assert prof["sec_status"] == "SEC ticker list not loaded" and prof["has_sec_filings"] is None


# ---- 8-K signed by the reaction after the filing ----------------------------------------------------------------

def _bars(rows: list[tuple[str, float]]) -> list[dict]:
    return [{"date": d, "open": c, "close": c} for d, c in rows]


BARS = _bars([("2026-12-01", 10.0), ("2026-12-02", 10.0), ("2026-12-03", 9.4), ("2026-12-04", 9.2),
              ("2026-12-07", 9.5), ("2026-12-08", 9.9)])


def test_8_01_is_no_longer_good_news_by_itself() -> None:
    assert sec_edgar.classify_8k_items(["8.01"]) == "UNSIGNED"
    assert sec_edgar.classify_8k_items(["1.01", "8.01"]) == "POSITIVE"


def test_results_release_followed_by_a_fall_is_negative() -> None:
    ev = {"filing_date": "2026-12-03", "items": ["2.02"], "sentiment": "EARNINGS"}
    sec_edgar.sign_events_by_reaction([ev], BARS)
    assert ev["sentiment"] == "NEGATIVE" and ev["reaction_return"] == pytest.approx(-0.08)
    assert ev["signed_by"] == "reaction" and "-8.0%" in ev["sentiment_basis"]


def test_results_release_followed_by_a_rise_is_positive_and_small_move_is_neutral() -> None:
    up = {"filing_date": "2026-12-07", "items": ["8.01"], "sentiment": "UNSIGNED"}
    flat = {"filing_date": "2026-12-02", "items": ["2.02"], "sentiment": "EARNINGS"}
    sec_edgar.sign_events_by_reaction([up, flat], BARS)
    assert up["sentiment"] == "POSITIVE" and up["reaction_return"] == pytest.approx(9.9 / 9.2 - 1, abs=1e-4)
    assert flat["sentiment"] == "NEGATIVE"  # 10.0 -> 9.4 over two sessions
    calm = {"filing_date": "2026-12-02", "items": ["2.02"], "sentiment": "EARNINGS"}
    sec_edgar.sign_events_by_reaction([calm], _bars([("2026-12-01", 10.0), ("2026-12-02", 10.1)]))
    assert calm["sentiment"] == "NEUTRAL"


def test_filing_with_no_session_since_stays_unsigned() -> None:
    ev = {"filing_date": "2026-12-09", "items": ["2.02"], "sentiment": "EARNINGS"}
    sec_edgar.sign_events_by_reaction([ev], BARS)
    assert ev["sentiment"] == "EARNINGS" and ev["sentiment_basis"] == "no completed session since the filing"
    item_signed = {"filing_date": "2026-12-03", "items": ["1.01"], "sentiment": "POSITIVE"}
    sec_edgar.sign_events_by_reaction([item_signed], BARS)
    assert "signed_by" not in item_signed  # events with a sign of their own are left alone


def test_bad_results_gap_is_not_a_long_catalyst() -> None:
    from src.screener.bucket_breakouts import score_bucket_1

    rec = {
        "ticker": "TEST",
        "market": {"close": 50.0, "sma50": 45.0, "sma200": 40.0, "high_20d": 55.0, "high_55d": 55.0,
                   "low_20d": 44.0, "rvol_20d": 3.0, "gap_pct": 0.05, "atr14": 1.5, "atr_extension": 1.0,
                   "market_cap": 2e9, "high_52w": 70.0},
        # a 2.02 the stock fell 8% on, then a +5% gap three sessions later
        "sec": {"eight_k_events": [{"filing_date": "2026-12-03", "items": ["2.02"], "sentiment": "NEGATIVE",
                                    "reaction_return": -0.08, "signed_by": "reaction"}]},
    }
    longs = [c for c in score_bucket_1(rec, config.load_universe_config()) if c["direction"] == "LONG"]
    assert not any("Gap" in r for c in longs for r in c["reasons"])


# ---- fails-to-deliver: saved files and stale fails ---------------------------------------------------------------

def _ftd_zip(rows: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("cnsfails202611a.txt", "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\n" + rows)
    return buf.getvalue()


def test_ftd_files_are_saved_and_read_from_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rows = "20261104|X|SQZ|90000|SQUEEZE CO|5.00\n"
    calls: list[str] = []

    def fake_get(self, url, timeout=None):
        calls.append(url)
        return _Resp(200, _ftd_zip(rows)) if url.endswith("202611a.zip") else _Resp(404)

    monkeypatch.setattr(finra_short.requests.Session, "get", fake_get)
    first: dict = {}
    finra_short.fetch_recent_sec_ftd(dt.date(2026, 12, 10), periods=1, report=first, cache_dir=tmp_path)
    assert first["ftd_periods_loaded"] == ["202611a"] and (tmp_path / "cnsfails202611a.zip").exists()
    n = len(calls)
    second: dict = {}
    ftd = finra_short.fetch_recent_sec_ftd(dt.date(2026, 12, 10), periods=1, report=second, cache_dir=tmp_path)
    assert second["ftd_periods_from_disk"] == ["202611a"] and "SQZ" in ftd
    assert not any(u.endswith("202611a.zip") for u in calls[n:])  # the saved half-month is never downloaded again


def test_row_without_price_keeps_quantity() -> None:
    out = finra_short.parse_sec_ftd_text("20261104|X|ABC|1000|ABC CO|.\n")
    assert out["ABC"][0].quantity_fails == 1000 and out["ABC"][0].price == 0.0


def test_stale_symbol_is_not_a_spike() -> None:
    rec = finra_short.FtdRecord("20261103", "X", "OLD", 500_000, 5.0, 2_500_000.0)
    dates = ["20261113", "20261112", "20261111", "20261110", "20261107"]
    s = finra_short.summarize_short_trends([], "OLD", ftd_records=[rec], float_shares=5e6, ftd_dates=dates,
                                           as_of=dt.date(2026, 12, 10))
    assert s["ftd_spike"] is False and s["latest_ftd_shares"] == 0 and s["ftd_status"] == "ok"
    fresh = finra_short.summarize_short_trends([], "OLD", ftd_records=[rec], float_shares=5e6,
                                               ftd_dates=["20261103"], as_of=dt.date(2026, 12, 10))
    assert fresh["ftd_spike"] is True


def test_too_old_ftd_data_never_spikes() -> None:
    rec = finra_short.FtdRecord("20261103", "X", "SQZ", 500_000, 5.0, 2_500_000.0)
    s = finra_short.summarize_short_trends([], "SQZ", ftd_records=[rec], float_shares=5e6, ftd_dates=["20261103"],
                                           as_of=dt.date(2027, 3, 1))
    assert s["ftd_spike"] is False and s["ftd_status"].startswith("fails-to-deliver data too old")


# ---- level distances on the card -------------------------------------------------------------------------------

def test_levels_basis_names_distances_and_levels_in_the_way() -> None:
    market = {"high_20d": 106.0, "high_55d": 118.0, "low_20d": 95.0, "sma50": 103.0, "atr14": 2.5}
    lv = build_levels("LONG", 100.0, raw_risk=5.0, bucket=1, market=market)
    basis = lv["levels_basis"]
    assert basis.startswith("Stop 5.0% away (2.00 x its average daily range)")
    assert "Target 11.0% away (20-day measured move)" in basis
    assert "Between price and target: 50-day average 103.00, 20-day high 106.00" in basis


def test_levels_basis_says_when_the_stop_was_capped() -> None:
    lv = build_levels("LONG", 13.05, raw_risk=4.0, bucket=2, market={})
    assert "capped at 15% of the price" in lv["levels_basis"]


def test_level_basis_line_shown_only_when_present() -> None:
    from src.render_html import _levels_line

    assert "Stop 5.0% away" in _levels_line({"levels_basis": "Stop 5.0% away"})
    assert _levels_line({}) == "" and _levels_line({"levels_basis": None}) == ""
