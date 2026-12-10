"""Sol audit 2026-12-03 finding 4: a card is matched to a screen candidate only on its exact ticker, side and bucket;
a card under a bucket (or side) the screen did not produce is cut, never recorded."""

from __future__ import annotations

from src.validate import repair_report, validate_report_text
from tests.driver_support import candidate, candidates_payload

HEAD = "# Equity Pulse Daily Research Brief — 2026-12-02\n\n## Plain-English Summary\nFine.\n\n## Investing Recommendations (Long)\n\n"


def _card(t: str, d: str = "LONG", bucket: int = 1) -> str:
    hz = {1: "1-5d", 2: "2-8w", 3: "1-6m+"}[bucket]
    tail = ("- **How this fails (Invalidation)**: Break below the stop.\n" if d == "LONG"
            else "- **Squeeze / Upside Hazard**: 4.1M shares trade freely.\n")
    return f"### [{d}] {t} — Bucket {bucket} ({hz})\n- **Plain-English Takeaway**: {t} moved.\n{tail}\n"


def test_a_card_under_the_wrong_bucket_is_cut_not_recorded() -> None:
    # Audit scenario: the screen has only a Bucket 1 long for ABC; the critic labels it Bucket 3.
    p = candidates_payload([candidate("ABC")])
    out, notes = repair_report(HEAD + _card("ABC", bucket=3), p)
    res = validate_report_text(out, p)
    assert res.parsed_signals == [] and res.cards_checked == 0
    assert [(d["ticker"], d["bucket"]) for d in notes["dropped"]] == [("ABC", 3)]
    assert "ABC (long, Bucket 3): cut by the page's own checks" in out


def test_a_card_on_the_wrong_side_is_cut() -> None:
    p = candidates_payload([candidate("ABC")])
    out, notes = repair_report(HEAD + _card("ABC", "SHORT"), p)
    assert validate_report_text(out, p).parsed_signals == []
    assert [d["direction"] for d in notes["dropped"]] == ["SHORT"]


def test_the_exact_candidate_is_still_recorded_with_its_bucket() -> None:
    p = candidates_payload([candidate("ABC"), candidate("ABC", bucket=3)])
    out, notes = repair_report(HEAD + _card("ABC", bucket=3), p)
    res = validate_report_text(out, p)
    assert notes["dropped"] == [] and [(s["ticker"], s["bucket"]) for s in res.parsed_signals] == [("ABC", 3)]
