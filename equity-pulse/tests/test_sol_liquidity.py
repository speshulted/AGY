"""Fixes for the confirmed findings of outputs/spec-audits/22fixes-sol-2026-12-03.md. No network, no real claude."""

from __future__ import annotations

from src.ingest.sec_edgar import extract_xbrl_fundamentals
from tests.test_data_side_fixes import _companyfacts, _inst


# --- Finding 2: overlapping investment tags are not double-counted -------------------------------------------

def test_runway_does_not_count_the_same_investments_twice() -> None:
    # Audit scenario: cash 20, ShortTermInvestments 80 and MarketableSecuritiesCurrent reporting the same 80.
    f = extract_xbrl_fundamentals(_companyfacts({
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2026-09-30", 20)]}},
        "ShortTermInvestments": {"units": {"USD": [_inst("2026-09-30", 80)]}},
        "MarketableSecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 80)]}},
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 80)]}},
    }))
    assert f.short_term_investments == 80.0 and f.liquid_assets == 100.0
    assert f.cash_runway_quarters == 2.0  # 100 / (200 / 4)


def test_components_are_summed_only_when_mutually_exclusive() -> None:
    # No aggregate tag: available-for-sale and held-to-maturity are separate classifications, so they add up.
    f = extract_xbrl_fundamentals(_companyfacts({
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2026-09-30", 20)]}},
        "ShortTermInvestments": {"units": {"USD": []}},
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 30)]}},
        "HeldToMaturitySecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 10)]}},
    }))
    assert f.short_term_investments == 40.0 and f.liquid_assets == 60.0
    # MarketableSecuritiesCurrent is itself an aggregate: used alone, never added to its parts.
    g = extract_xbrl_fundamentals(_companyfacts({
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2026-09-30", 20)]}},
        "ShortTermInvestments": {"units": {"USD": []}},
        "MarketableSecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 40)]}},
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 30)]}},
        "HeldToMaturitySecuritiesCurrent": {"units": {"USD": [_inst("2026-09-30", 10)]}},
    }))
    assert g.short_term_investments == 40.0 and g.liquid_assets == 60.0


# --- Finding 3: a stale combined cash+investments tag never overrides current balances -------------------------

def test_stale_combined_cash_tag_does_not_override_current_balances() -> None:
    # Audit scenario: combined tag last reported 600 in 2023; now cash 20 and short-term investments 30.
    f = extract_xbrl_fundamentals(_companyfacts({
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2026-09-30", 20)]}},
        "ShortTermInvestments": {"units": {"USD": [_inst("2026-09-30", 30)]}},
        "CashCashEquivalentsAndShortTermInvestments": {"units": {"USD": [_inst("2023-12-31", 600, "10-K")]}},
    }))
    assert f.liquid_assets == 50.0 and f.short_term_investments == 30.0


def test_combined_tag_used_when_it_is_the_newest_balance() -> None:
    # A company that moved to the combined tag: its newest figure is the combined one.
    f = extract_xbrl_fundamentals(_companyfacts({
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_inst("2025-12-31", 20, "10-K")]}},
        "ShortTermInvestments": {"units": {"USD": [_inst("2025-12-31", 30, "10-K")]}},
        "CashCashEquivalentsAndShortTermInvestments": {"units": {"USD": [_inst("2026-09-30", 70)]}},
    }))
    assert f.liquid_assets == 70.0
