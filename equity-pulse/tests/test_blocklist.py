"""Standing rule: the do_not_trade blocklist (GOOG, GOOGL) is enforced by config, the universe filter and the validator."""

import dataclasses

from src.config import load_universe_config
from src.screener.filters import passes_universe_filter
from src.validate import validate_report_text


def _liquid_record(ticker: str) -> dict:
    return {
        "ticker": ticker,
        "market": {
            "close": 180.0,
            "market_cap": 2_000_000_000_000.0,
            "avg_dollar_vol_20d": 5_000_000_000.0,
            "exchange": "NASDAQ",
            "quote_type": "EQUITY",
        },
        "sec": {"has_sec_filings": True},
    }


def test_default_config_blocks_goog_and_googl() -> None:
    assert {"GOOG", "GOOGL"} <= load_universe_config().do_not_trade


def test_googl_fails_universe_filter_with_default_config() -> None:
    for t in ("GOOG", "GOOGL"):
        ok, reason = passes_universe_filter(_liquid_record(t), load_universe_config())
        assert not ok and reason == "blocklisted_do_not_trade"


def test_extra_blocklisted_ticker_is_blocked() -> None:
    cfg = dataclasses.replace(load_universe_config(), do_not_trade={"XYZ"})
    ok, reason = passes_universe_filter(_liquid_record("XYZ"), cfg)
    assert not ok and reason == "blocklisted_do_not_trade"


def test_validator_rejects_a_blocklisted_card() -> None:
    report = (
        "# Brief\n\n## Investing Recommendations (Long)\n\n### [LONG] GOOGL — Bucket 1 (1-5d)\n"
        "- **Ref Price**: $180.00 | **RVOL**: 2.00x\n"
        "- **Entry Zone**: $179.00 - $181.00 | **Stop Price**: $170.00 | **Target Price**: $202.00\n"
        "- **How this fails (Invalidation)**: close below stop.\n"
    )
    payload = {"buckets": {"bucket_1": [{"ticker": "GOOGL", "direction": "LONG", "bucket": 1, "ref_price": 180.0,
                                         "entry_low": 179.0, "entry_high": 181.0, "stop_price": 170.0,
                                         "target_price": 202.0}]}}
    res = validate_report_text(report, payload, cfg=load_universe_config())
    assert not res.ok and any("do_not_trade" in e for e in res.errors)
