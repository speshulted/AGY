"""Review of Ted's code, 2026-12-10: operating companies named "Trust" stay in; fund trusts stay out; tied
long-horizon setups no longer rank alphabetically."""
from src.ingest.universe import _is_common_equity


def test_trust_named_operating_companies_are_kept_and_fund_trusts_dropped() -> None:
    assert _is_common_equity("NTRS", "Northern Trust Corporation - Common Stock", "N", "N")
    assert _is_common_equity("DLR", "Digital Realty Trust, Inc. Common Stock", "N", "N")
    assert not _is_common_equity(
        "BBN", "BlackRock Taxable Municipal Bond Trust Common Shares of Beneficial Interest", "N", "N")
    assert not _is_common_equity("BAR", "GraniteShares Gold Trust Shares of Beneficial Interest", "N", "N")


def test_dilution_bankruptcy_and_auditor_8ks_are_not_good_news() -> None:
    from src.ingest.sec_edgar import classify_8k_items

    assert classify_8k_items(["1.01", "2.01", "3.02"]) == "MIXED"  # a deal plus an unregistered share sale
    for item in ("1.03", "2.04", "4.01"):
        assert classify_8k_items([item]) == "NEGATIVE"
    assert classify_8k_items(["2.02"]) == "POSITIVE"  # unchanged here; its sign is a separate open item


def test_value_base_setups_rank_by_strength_not_alphabet() -> None:
    from src.config import load_universe_config
    from src.ingest.universe import select_pass2_candidates

    base = {"stabilizing_rs": True, "rvol_20d": 1.0, "avg_dollar_vol_20d": 9_000_000.0}
    snaps = {
        "AAAA": {**base, "close": 24.5, "low_52w": 20.0},  # 22.5% above its low: weak base
        "ZZZZ": {**base, "close": 20.2, "low_52w": 20.0},  # 1% above its low: strong base
    }
    picked = select_pass2_candidates(snaps, [], load_universe_config(), max_enrich=1)
    assert [x["ticker"] for x in picked] == ["ZZZZ"]
