"""Sol audit 2026-12-03 finding 5: the number check matches a figure only against JSON values of the same kind
(dollars, percent, times), keeps an explicit sign, and narrows a dollar figure to the field its words name. Flag-only."""

from __future__ import annotations

from src.validate import unmatched_figures
from tests.driver_support import candidate


def _c(**extra) -> dict:
    c = candidate("AAAA")
    c.update({"market_cap": 300_000_000.0, **extra})
    c["metrics"].update({"close": 100.0, "prev_close": 95.0, "avg_dollar_vol_20d": 100_000_000.0})
    return c


def _takeaway(text: str) -> str:
    return f"- **Plain-English Takeaway**: {text}\n"


def test_a_market_value_is_not_confirmed_by_the_dollar_volume() -> None:
    # Audit scenario: true market cap $300M, average dollar volume $100M.
    assert unmatched_figures(_takeaway("The company is worth $100 million."), _c()) == ["$100 million"]
    assert unmatched_figures(_takeaway("The company is worth $300 million."), _c()) == []
    assert unmatched_figures(_takeaway("About $100 million trades a day on average volume."), _c()) == []


def test_an_explicit_sign_must_agree() -> None:
    c = _c(reasons=["Gap -5.0% on 8-K"])
    c["metrics"].update({"close": 95.0, "prev_close": 100.0})
    assert unmatched_figures(_takeaway("The stock moved +5.0% on the filing."), c) == ["+5.0%"]
    assert unmatched_figures(_takeaway("The stock moved -5.0% on the filing."), c) == []
    assert unmatched_figures(_takeaway("The stock fell 5.0% on the filing."), c) == []


def test_a_price_never_confirms_a_ratio_or_a_huge_percent() -> None:
    # Re-audit finding 1: a $5 stock with RVOL 2x; "RVOL 5.0x" and "+500%" must be flagged.
    c = dict(candidate("AAAA", ref=5.0), rvol_20d=2.0)
    c["metrics"].update({"close": 5.0, "prev_close": 5.2, "rvol_20d": 2.0})
    drivers = "- **Deterministic Drivers**: RVOL 5.0x usual.\n"
    assert unmatched_figures(drivers, c) == ["5.0x"]
    assert unmatched_figures(_takeaway("The stock moved +500% today."), c) == ["+500%"]
    # the true figures still pass
    assert unmatched_figures("- **Deterministic Drivers**: RVOL 2.0x usual, price $5.00.\n", c) == []


def test_fields_keep_their_own_unit() -> None:
    c = dict(candidate("AAAA"), options_flow={"atm_iv": 0.452, "avg_atm_spread_pct": 0.031},
             earnings={"change_pct": 12.5, "days_to_earnings": 20})
    c["metrics"].update({"gap_pct": 0.2281, "float_shares": 40_000_000.0})
    ok = _takeaway("Gapped 22.8%, implied swing 45.2%, spread 3.1%, estimates up 12.5%.")
    assert unmatched_figures(ok, c) == []
    # a share count is not dollars, and a fraction stored as 0.2281 is not 0.2281%
    assert unmatched_figures(_takeaway("A $40 million float and a 0.23% gap."), c) == ["$40 million", "0.23%"]


def test_a_percent_is_not_confirmed_by_a_dollar_price() -> None:
    # ref price $100 and stop $95 are prices; "95.0%" is no such figure (95 / 100 = 0.95 is not a stored percent).
    c = candidate("AAAA")
    assert unmatched_figures(_takeaway("A 95.0% chance it holds."), c) == ["95.0%"]
    assert unmatched_figures(_takeaway("The stop is $95.00."), c) == []
