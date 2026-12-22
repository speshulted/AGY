"""Hermetic unit tests for the strictly read-only Charles Schwab integration suite:
1. Hard read-only HTTP guardrail (blocks order placement/cancel/preview & non-GET writes)
2. OAuth2 callback code decoding, token storage (non-secret status), and auto-refresh
3. Live Schwab option chains, Greeks, and Dealer GEX (Call Wall / Put Wall / Zero-Gamma)
4. Read-only portfolio & open-orders sync round-tripping through `parse_positions_csv` & `parse_orders_csv`
5. Intraday Entry-Zone / Stop / Target alert evaluation and deduplication
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

import pytest

from src.config import load_universe_config
from src.ingest.options_flow import fetch_options_flow
from src.ingest.schwab_client import (
    SCHWAB_TOKEN_URL,
    SchwabReadOnlyClient,
    SchwabReadOnlyViolationError,
    _assert_readonly_request,
    build_authorize_url,
    check_schwab_reauth_needed,
    compute_gex_profile,
    extract_code_from_callback,
    run_schwab_reauth_check,
)
from src.intraday_alerts import evaluate_intraday_setups, run_intraday_alert_check
from src.portfolio import parse_orders_csv, parse_positions_csv
from src.render_html import render_report_html
from src.schwab_sync import format_schwab_option_symbol, sync_schwab_portfolio
from src.screener.bucket_breakouts import score_bucket_1
from src.tos_export import extract_tos_data, render_thinkscript


def test_readonly_guardrail_blocks_orders_and_writes() -> None:
    # Allowed read-only endpoints + OAuth token endpoint
    _assert_readonly_request("POST", SCHWAB_TOKEN_URL)
    _assert_readonly_request("GET", "https://api.schwabapi.com/marketdata/v1/quotes")
    _assert_readonly_request("GET", "https://api.schwabapi.com/marketdata/v1/chains")
    _assert_readonly_request("GET", "https://api.schwabapi.com/trader/v1/accounts")
    _assert_readonly_request("GET", "https://api.schwabapi.com/trader/v1/accounts/HASH123/orders")

    # Forbidden order placement / modification / preview endpoints
    for method, url in (
        ("POST", "https://api.schwabapi.com/trader/v1/accounts/HASH123/orders"),
        ("PUT", "https://api.schwabapi.com/trader/v1/accounts/HASH123/orders/999"),
        ("DELETE", "https://api.schwabapi.com/trader/v1/accounts/HASH123/orders/999"),
        ("POST", "https://api.schwabapi.com/trader/v1/accounts/HASH123/previewOrder"),
        ("GET", "https://api.schwabapi.com/trader/v1/accounts/HASH123/previewOrder"),
        ("GET", "https://evil.example.com/marketdata/v1/quotes"),
    ):
        with pytest.raises(SchwabReadOnlyViolationError):
            _assert_readonly_request(method, url)


def test_oauth_code_extraction_exchange_and_auto_refresh(tmp_path: Path) -> None:
    url = build_authorize_url("MY_KEY", "https://127.0.0.1:8182")
    assert "client_id=MY_KEY" in url and "redirect_uri=https%3A%2F%2F127.0.0.1%3A8182" in url

    raw_cb = "https://127.0.0.1:8182/?code=C0.b2F1dGgy%40&session=xyz123"
    assert extract_code_from_callback(raw_cb) == "C0.b2F1dGgy@"

    class _Resp:
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            self.status_code = status
            self._body = body

        def json(self) -> dict[str, Any]:
            return self._body

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _FakeSession:
        def __init__(self) -> None:
            self.posts: list[dict[str, Any]] = []
            self.gets: list[str] = []

        def post(self, url, headers=None, data=None, timeout=None):
            self.posts.append({"url": url, "data": data})
            if data["grant_type"] == "authorization_code":
                return _Resp(200, {"access_token": "ACC_1", "refresh_token": "REF_1", "expires_in": 1800})
            return _Resp(200, {"access_token": "ACC_2", "refresh_token": "REF_1", "expires_in": 1800})

        def get(self, url, headers=None, params=None, timeout=None):
            self.gets.append(url)
            return _Resp(200, {"SPY": {"quote": {"lastPrice": 600.0, "bidPrice": 599.95, "askPrice": 600.05}}})

    sess = _FakeSession()
    tpath = tmp_path / "schwab_tokens.json"
    client = SchwabReadOnlyClient(
        app_key="K", app_secret="S", callback_url="https://127.0.0.1:8182", token_path=tpath, session=sess
    )
    st = client.exchange_authorization_code(raw_cb)
    assert st["access_token_valid"] is True and st["refresh_token_valid"] is True
    assert "ACC_1" not in json.dumps(st) and "REF_1" not in json.dumps(st)

    # Simulate expiring access token -> triggers automatic refresh on next GET
    tok = json.loads(tpath.read_text(encoding="utf-8"))
    tok["access_expires_at"] = time.time() - 10
    tpath.write_text(json.dumps(tok), encoding="utf-8")
    client._tokens = None

    q = client.get_quotes(["SPY"])
    assert q["SPY"]["quote"]["lastPrice"] == 600.0
    assert len(sess.posts) == 2 and sess.posts[1]["data"]["grant_type"] == "refresh_token"


def _sample_schwab_chain(spot: float = 100.0) -> dict[str, Any]:
    return {
        "symbol": "TEST",
        "underlyingPrice": spot,
        "callExpDateMap": {
            "2027-01-15:24": {
                "100.0": [{"strikePrice": 100.0, "bid": 4.00, "ask": 4.20, "last": 4.10, "totalVolume": 1200, "openInterest": 500, "volatility": 42.0, "delta": 0.52, "gamma": 0.04, "theta": -0.08}],
                "102.0": [{"strikePrice": 102.0, "bid": 2.90, "ask": 3.10, "last": 3.00, "totalVolume": 900, "openInterest": 4500, "volatility": 41.0, "delta": 0.44, "gamma": 0.05, "theta": -0.07}],
                "110.0": [{"strikePrice": 110.0, "bid": 0.90, "ask": 1.00, "last": 0.95, "totalVolume": 300, "openInterest": 1000, "volatility": 40.0, "delta": 0.20, "gamma": 0.02, "theta": -0.04}],
            }
        },
        "putExpDateMap": {
            "2027-01-15:24": {
                "95.0": [{"strikePrice": 95.0, "bid": 1.80, "ask": 2.00, "last": 1.90, "totalVolume": 400, "openInterest": 3000, "volatility": 45.0, "delta": -0.32, "gamma": 0.03, "theta": -0.06}],
                "100.0": [{"strikePrice": 100.0, "bid": 3.80, "ask": 4.00, "last": 3.90, "totalVolume": 300, "openInterest": 400, "volatility": 43.0, "delta": -0.48, "gamma": 0.04, "theta": -0.08}],
            }
        },
    }


def test_schwab_option_chain_gex_call_wall_tos_and_html() -> None:
    raw = _sample_schwab_chain(spot=100.0)
    gex = compute_gex_profile(raw, 100.0)
    assert gex["available"] is True
    assert gex["call_wall"] == 102.0
    assert gex["put_wall"] == 95.0
    assert gex["regime"] == "POSITIVE_GAMMA"

    class _FakeSchwab:
        def get_option_chain(self, symbol, **kw):
            return raw

    opt = fetch_options_flow("TEST", 100.0, dt.date(2026, 12, 22), schwab_client=_FakeSchwab())
    assert opt["source"] == "schwab"
    assert opt["has_options"] is True and opt["options_liquid"] is True
    assert opt["gex"]["call_wall"] == 102.0 and opt["gex"]["put_wall"] == 95.0
    # Real Greeks preserved in chain_quotes
    q_calls = opt["chain_quotes"]["2027-01-15"]["CALL"]
    assert any(c.get("delta") == 0.52 and c.get("gamma") == 0.04 for c in q_calls)

    # Bucket 1 Long breakout warns when Call Wall ($102) sits within 2.5% overhead
    cfg = load_universe_config()
    rec = {
        "ticker": "TEST",
        "market": {
            "close": 100.0, "sma50": 92.0, "sma200": 85.0, "high_20d": 98.0, "high_55d": 99.0,
            "atr14": 2.5, "atr_extension": 1.0, "rvol_20d": 2.6, "market_cap": 2_000_000_000, "high_52w": 130.0,
        },
        "sec": {"eight_k_events": [], "dilution": {}},
        "options_flow": opt,
    }
    cands = score_bucket_1(rec, cfg)
    assert len(cands) == 1
    assert any("CALL WALL RESISTANCE" in w for w in cands[0]["warnings"])

    # thinkScript overlay plots EP_CallWall & EP_PutWall, and HTML shows Dealer GEX
    c0 = cands[0]
    md = (
        "# Equity Pulse Daily Research Brief — 2026-12-22\n\n## Investing Recommendations (Long)\n\n"
        f"### [LONG] TEST — Bucket 1 (1-5d)\n"
        f"- **Plain-English Takeaway**: Breakout above 55d high.\n"
        f"- **Ref Price**: ${c0['ref_price']:.2f} | **RVOL**: {c0['rvol_20d']:.2f}x | **Market Cap**: $2,000,000,000\n"
        f"- **Entry Zone**: ${c0['entry_low']:.2f} - ${c0['entry_high']:.2f} | **Stop Price**: ${c0['stop_price']:.2f} | **Target Price**: ${c0['target_price']:.2f} (R:R {c0['reward_risk_ratio']:.2f})\n"
        f"- **How this fails (Invalidation)**: Break below stop.\n"
    )
    payload = {"run_date": "2026-12-22", "buckets": {"bucket_1": [c0]}}
    tos_data = extract_tos_data(md, payload, None, cfg=cfg)
    ts_code = render_thinkscript(tos_data)
    assert 'plot EP_CallWall = if showGexWalls then (if GetSymbol() == "TEST" then 102.00' in ts_code
    assert 'plot EP_PutWall  = if showGexWalls then (if GetSymbol() == "TEST" then 95.00' in ts_code

    html_doc = render_report_html(md, payload)
    assert "Dealer GEX:" in html_doc and "Call Wall $102.00" in html_doc
    assert "blocklist" not in html_doc.lower()


def test_schwab_sync_roundtrips_positions_and_orders_csv(tmp_path: Path) -> None:
    assert format_schwab_option_symbol("NVDA  270115C00150000") == "NVDA 01/15/2027 150.00 C"

    class _FakeAccountsClient:
        def get_accounts(self, include_positions=True):
            return [
                {
                    "securitiesAccount": {
                        "accountNumber": "12345678",
                        "currentBalances": {"cashBalance": 4500.0, "moneyMarketFund": 500.0},
                        "positions": [
                            {
                                "longQuantity": 200.0,
                                "shortQuantity": 0.0,
                                "averagePrice": 110.0,
                                "marketValue": 28000.0,
                                "instrument": {"assetType": "EQUITY", "symbol": "NVDA", "description": "NVIDIA CORP"},
                            },
                            {
                                "longQuantity": 0.0,
                                "shortQuantity": 1.0,
                                "averagePrice": 3.50,
                                "marketValue": -250.0,
                                "instrument": {"assetType": "OPTION", "symbol": "NVDA  270115C00150000", "description": "NVDA CALL"},
                            },
                        ],
                    }
                }
            ]

        def get_account_numbers(self):
            return [{"accountNumber": "12345678", "hashValue": "HASH_ABC"}]

        def get_orders(self, account_hash, from_entered_time, to_entered_time):
            return [
                {
                    "status": "WORKING",
                    "orderType": "STOP",
                    "stopPrice": 128.0,
                    "duration": "GTC",
                    "enteredTime": "2026-12-20T14:30:00+0000",
                    "orderLegCollection": [
                        {
                            "instruction": "SELL",
                            "quantity": 100,
                            "instrument": {"assetType": "EQUITY", "symbol": "NVDA", "description": "NVIDIA CORP"},
                        }
                    ],
                }
            ]

    pos_csv = tmp_path / "positions.csv"
    ord_csv = tmp_path / "orders.csv"
    res = sync_schwab_portfolio(_FakeAccountsClient(), positions_path=pos_csv, orders_path=ord_csv)
    assert res["ok"] is True and res["positions_count"] == 2 and res["orders_count"] == 1

    parsed_pos = parse_positions_csv(pos_csv)
    assert parsed_pos["cash_usd"] == 5000.0
    syms = {h["symbol"]: h for h in parsed_pos["holdings"]}
    assert "NVDA" in syms and syms["NVDA"]["qty"] == 200.0 and syms["NVDA"]["avg_cost"] == 110.0
    assert "NVDA 01/15/2027 150.00 C" in syms and syms["NVDA 01/15/2027 150.00 C"]["is_option"] is True

    parsed_ord = parse_orders_csv(ord_csv)
    assert len(parsed_ord["open_orders"]) == 1
    assert parsed_ord["open_orders"][0]["symbol"] == "NVDA"
    assert parsed_ord["open_orders"][0]["is_downside_stop"] is True


def test_intraday_alerts_entry_stop_target_and_dedup(tmp_path: Path) -> None:
    setups = [
        {"ticker": "AAA", "direction": "LONG", "bucket": 1, "horizon": "1-5d", "entry_low": 99.0, "entry_high": 101.0, "stop_price": 95.0, "target_price": 112.0, "reward_risk_ratio": 2.4},
        {"ticker": "BBB", "direction": "LONG", "bucket": 2, "horizon": "2-8w", "entry_low": 49.0, "entry_high": 51.0, "stop_price": 45.0, "target_price": 62.0, "reward_risk_ratio": 2.4},
        {"ticker": "CCC", "direction": "SHORT", "bucket": 1, "horizon": "1-5d", "entry_low": 29.0, "entry_high": 31.0, "stop_price": 33.0, "target_price": 22.0, "reward_risk_ratio": 2.6},
    ]
    quotes = {
        "AAA": {"quote": {"lastPrice": 100.25, "bidPrice": 100.20, "askPrice": 100.30}},  # IN_ENTRY_ZONE
        "BBB": {"quote": {"lastPrice": 44.50, "bidPrice": 44.45, "askPrice": 44.55}},     # STOP_BREACHED
        "CCC": {"quote": {"lastPrice": 21.80, "bidPrice": 21.75, "askPrice": 21.85}},     # TARGET_REACHED
    }
    trig = evaluate_intraday_setups(setups, quotes)
    by_sym = {t["ticker"]: t["event"] for t in trig}
    assert by_sym == {"AAA": "IN_ENTRY_ZONE", "BBB": "STOP_BREACHED", "CCC": "TARGET_REACHED"}

    rep = tmp_path / "2026-12-22.md"
    rep.write_text(
        "# Equity Pulse Daily Research Brief — 2026-12-22\n\n## Investing Recommendations (Long)\n\n"
        "### [LONG] AAA — Bucket 1 (1-5d)\n"
        "- **Ref Price**: $100.00 | **RVOL**: 2.50x | **Market Cap**: $1,000,000,000\n"
        "- **Entry Zone**: $99.00 - $101.00 | **Stop Price**: $95.00 | **Target Price**: $112.00 (R:R 2.40)\n"
        "- **How this fails (Invalidation)**: Break below $95.00.\n",
        encoding="utf-8",
    )
    res = run_intraday_alert_check(
        rep, None, quotes, as_of="2026-12-22", state_path=tmp_path / "state.json", dry_run=True
    )
    assert res["ok"] is True and res["new_alert_count"] == 1
    assert "IN ENTRY ZONE" in res["digest"]


def test_schwab_7day_reauth_lifecycle_and_interactive_renewal(tmp_path: Path) -> None:
    # 1. Unconfigured -> not needed
    c_none = SchwabReadOnlyClient(app_key="", app_secret="", token_path=tmp_path / "none.json")
    st_none = check_schwab_reauth_needed(c_none)
    assert st_none["configured"] is False and st_none["reauth_needed"] is False and st_none["status_code"] == "NOT_CONFIGURED"

    # 2. Configured, missing token -> MISSING_TOKEN
    tpath = tmp_path / "schwab_tokens.json"
    class _Resp:
        status_code = 200
        def json(self):
            return {"access_token": "NEW_ACC", "refresh_token": "NEW_REF", "expires_in": 1800}

    class _FakeSess:
        def post(self, *a, **k):
            return _Resp()

    c = SchwabReadOnlyClient(app_key="K", app_secret="S", callback_url="https://127.0.0.1:8182", token_path=tpath, session=_FakeSess())
    assert check_schwab_reauth_needed(c)["status_code"] == "MISSING_TOKEN"

    # 3. Healthy token (5 days left) -> OK, writes no reminder file
    tpath.write_text(json.dumps({
        "access_token": "A", "refresh_token": "R",
        "access_expires_at": time.time() + 1800,
        "refresh_expires_at": time.time() + 5 * 86400,
    }), encoding="utf-8")
    c._tokens = None
    ok_md = tmp_path / "ok.md"
    ok_res = run_schwab_reauth_check(c, warn_before_hours=36.0, out_md=ok_md)
    assert ok_res["status_code"] == "OK" and ok_res["reauth_needed"] is False and not ok_md.exists()

    # 4. Expiring within 36h (Day 6: 20 hours left) -> EXPIRING_SOON, writes Markdown, notifies dry-run, opens browser & renews
    tpath.write_text(json.dumps({
        "access_token": "A", "refresh_token": "R",
        "access_expires_at": time.time() + 1800,
        "refresh_expires_at": time.time() + 20 * 3600,
    }), encoding="utf-8")
    c._tokens = None
    opened: list[str] = []
    due_md = tmp_path / "due.md"
    res = run_schwab_reauth_check(
        c,
        warn_before_hours=36.0,
        open_browser=True,
        notify=True,
        dry_run=True,
        state_path=tmp_path / "alert_state.json",
        out_md=due_md,
        browser_opener=lambda u: opened.append(u),
        input_fn=lambda _p: "https://127.0.0.1:8182/?code=FRESH_CODE%40",
    )
    assert due_md.exists() and "Schwab API 7-Day Re-Auth" in due_md.read_text(encoding="utf-8")
    assert res["notification"]["dry_run"] is True
    assert len(opened) == 1 and "api.schwabapi.com/v1/oauth/authorize" in opened[0]
    assert res["reauthenticated"] is True and res["status_code"] == "OK" and res["reauth_needed"] is False
    # After renewal, token has ~7 days remaining again
    post = check_schwab_reauth_needed(c, warn_before_hours=36.0)
    assert post["status_code"] == "OK" and post["refresh_expires_in_hours"] > 160.0
