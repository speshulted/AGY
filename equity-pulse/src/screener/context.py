"""What every candidate carries for the analysts, whichever bucket found it (review item 1, 2026-12-03).

The screen used to pass only a one-line reason and bare filing links, so the analysts never saw the Form 4 and 8-K
detail ingest had already parsed. Every candidate now carries the same blocks, built from the ingested record:
`sec` (Form 4 transactions, 8-K events, SIC), `fundamentals`, `dilution`, `short_interest`, `earnings`,
`forensic_applicability`, `float_estimated`, `earnings_date_known`, and `data_gaps` (a reason for each block that is
missing or partial). Nothing is left out silently: an absent block is null and `data_gaps` says why.
Lists are newest first and bounded so the candidates JSON stays readable in the analyst prompt.
"""

from __future__ import annotations

from typing import Any

from src.ingest.sec_edgar import forensic_applicability

FORM4_LIMIT = 15
EIGHT_K_LIMIT = 10
LEGACY = "not recorded (ingested before 2026-12-03)"

FORM4_CODES = {
    "P": "open-market buy",
    "S": "open-market sale",
    "A": "grant or award",
    "M": "option exercise",
    "X": "option exercise",
    "F": "shares withheld for tax",
    "G": "gift",
    "D": "returned to the company",
    "C": "conversion",
    "J": "other",
}

EIGHT_K_ITEMS = {
    "1.01": "material agreement signed",
    "1.02": "material agreement ended",
    "1.03": "bankruptcy or receivership",
    "2.01": "acquisition or sale of assets completed",
    "2.02": "quarterly results",
    "2.03": "new debt or obligation",
    "2.04": "debt accelerated",
    "2.05": "restructuring or exit costs",
    "2.06": "impairment",
    "3.01": "listing standard notice or delisting",
    "3.02": "unregistered share sale",
    "3.03": "shareholder rights changed",
    "4.01": "auditor changed",
    "4.02": "earlier financial statements no longer reliable",
    "5.01": "change in control",
    "5.02": "director or officer change",
    "5.03": "charter or bylaw change",
    "5.07": "shareholder vote results",
    "7.01": "Regulation FD disclosure",
    "8.01": "other events",
    "9.01": "financial statements and exhibits",
}


def _role(tx: dict[str, Any]) -> str:
    title = str(tx.get("insider_title") or "").strip()
    if title:
        return title
    if tx.get("is_officer"):
        return "Officer"
    if tx.get("is_director"):
        return "Director"
    return "10% owner or other"


def _form4(tx: dict[str, Any]) -> dict[str, Any]:
    code = str(tx.get("transaction_code") or "").upper()
    is_10b5 = bool(tx.get("is_10b5_1"))
    is_tax = bool(tx.get("is_tax_withholding")) or code == "F"
    is_disc = bool(tx.get("is_discretionary", code in {"P", "S"} and not is_10b5 and not is_tax))
    out: dict[str, Any] = {
        "date": tx.get("transaction_date") or None,
        "who": tx.get("insider_name") or None,
        "role": _role(tx),
        "is_officer": bool(tx.get("is_officer")),
        "is_director": bool(tx.get("is_director")),
        "code": code or None,
        "code_meaning": FORM4_CODES.get(code, "other"),
        "is_10b5_1": is_10b5,
        "is_tax_withholding": is_tax,
        "is_discretionary": is_disc,
        "shares": tx.get("shares"),
        "price": tx.get("price"),
        "value_usd": tx.get("value_usd"),
        "filing_url": tx.get("filing_url") or None,
    }
    if tx.get("footnote_excerpt"):
        out["footnote_excerpt"] = str(tx["footnote_excerpt"])
    return out


def _eight_k(ev: dict[str, Any]) -> dict[str, Any]:
    items = [str(i).strip() for i in (ev.get("items") or []) if str(i).strip()]
    return {
        "date": ev.get("filing_date") or None,
        "items": items,
        "item_meanings": [EIGHT_K_ITEMS.get(i, "other item") for i in items],
        "sentiment": ev.get("sentiment") or None,
        "sentiment_basis": ev.get("sentiment_basis") or None,
        "reaction_return": ev.get("reaction_return"),
        "filing_url": ev.get("filing_url") or None,
    }


def _insider_summary(txs: list[dict[str, Any]]) -> dict[str, Any]:
    def total(code: str, planned: bool | None = None) -> tuple[int, float]:
        rows = [t for t in txs if str(t.get("transaction_code")).upper() == code
                and (planned is None or bool(t.get("is_10b5_1")) == planned)]
        return len(rows), round(sum(float(t.get("value_usd") or 0.0) for t in rows), 2)

    buys, buys_usd = total("P")
    sales, sales_usd = total("S")
    planned, planned_usd = total("S", planned=True)
    tax_rows = [
        t for t in txs
        if str(t.get("transaction_code")).upper() == "F"
        or (str(t.get("transaction_code")).upper() == "S" and bool(t.get("is_tax_withholding")))
    ]
    disc_sales_rows = [
        t for t in txs
        if str(t.get("transaction_code")).upper() == "S"
        and not bool(t.get("is_10b5_1"))
        and not bool(t.get("is_tax_withholding"))
        and bool(t.get("is_discretionary", True))
    ]
    return {
        "open_market_buys": buys, "open_market_buys_usd": buys_usd,
        "open_market_sales": sales, "open_market_sales_usd": sales_usd,
        "discretionary_sales": len(disc_sales_rows),
        "discretionary_sales_usd": round(sum(float(t.get("value_usd") or 0.0) for t in disc_sales_rows), 2),
        "planned_10b5_1_sales": planned, "planned_10b5_1_sales_usd": planned_usd,
        "tax_withholding_sales": len(tax_rows),
        "tax_withholding_sales_usd": round(sum(float(t.get("value_usd") or 0.0) for t in tax_rows), 2),
        "window_days": 14,
    }


def candidate_context(record: dict[str, Any]) -> dict[str, Any]:
    """The shared blocks for one candidate, from its ingested record."""
    sec = record.get("sec") or {}
    market = record.get("market") or {}
    gaps: dict[str, str] = {}

    txs = sorted(sec.get("form4_transactions") or [], key=lambda t: str(t.get("transaction_date") or ""), reverse=True)
    events = sorted(sec.get("eight_k_events") or [], key=lambda e: str(e.get("filing_date") or ""), reverse=True)
    if not sec:
        gaps["sec"] = "no SEC record was ingested for this ticker"
    sec_status = sec.get("sec_status") or (LEGACY if sec else None)
    if sec and sec_status not in ("ok", LEGACY):
        gaps["sec"] = sec_status
    form4_status = sec.get("form4_status") or (LEGACY if sec else "no SEC record")
    if len(txs) > FORM4_LIMIT:
        form4_status += f"; showing the newest {FORM4_LIMIT} of {len(txs)} transactions"
    sec_block = {
        "cik": sec.get("cik"),
        "sic": sec.get("sic"),
        "sic_description": sec.get("sic_description"),
        "has_recent_24h_filing": bool(sec.get("has_recent_24h_filing")),
        "form4_transactions": [_form4(t) for t in txs[:FORM4_LIMIT]],
        "form4_transactions_total": len(txs),
        "form4_status": form4_status,
        "insider_summary": _insider_summary(txs),
        "eight_k_events": [_eight_k(e) for e in events[:EIGHT_K_LIMIT]],
        "eight_k_status": (f"{len(events)} 8-K filings in the last 14 days" if events
                           else ("no 8-K filed in the last 14 days" if sec_status in ("ok", LEGACY) else form4_status)),
        "sec_status": sec_status,
    }

    fundamentals = sec.get("fundamentals") or None
    fundamentals_status = sec.get("fundamentals_status") or (LEGACY if fundamentals else "no SEC record")
    if not fundamentals or not any(v is not None for v in fundamentals.values()):
        fundamentals = None
        gaps["fundamentals"] = fundamentals_status if fundamentals_status != LEGACY else "no XBRL figures"
    elif fundamentals_status not in ("ok", LEGACY):
        gaps["fundamentals"] = fundamentals_status

    dilution = sec.get("dilution") or None
    if dilution is None:
        gaps["dilution"] = "no SEC filing list was read for this ticker"

    short_interest = record.get("short_interest") or None
    if short_interest is None:
        gaps["short_interest"] = "no FINRA short-volume record for this ticker"

    earnings = dict(record.get("earnings") or {})
    if not earnings:
        gaps["earnings"] = "no earnings record was ingested"
    if earnings.get("days_to_earnings") is None and market.get("days_to_earnings") is not None:
        earnings.update(days_to_earnings=market["days_to_earnings"], earnings_date_known=True,
                        earnings_date_source="yahoo", earnings_date_status="known")
    earnings_date_known = bool(earnings.get("earnings_date_known")) or earnings.get("days_to_earnings") is not None
    if not earnings_date_known:
        gaps["earnings_date"] = earnings.get("earnings_date_status") or "unknown: no earnings calendar read"
    if not earnings.get("eps_revision_known"):
        detail = earnings.get("eps_revision_detail")
        gaps["eps_revision"] = detail if isinstance(detail, str) else "unknown: no estimate-revision source read"
    earnings.setdefault("eps_revision_direction", "UNKNOWN")
    earnings.setdefault("eps_revision_known", False)
    earnings["earnings_date_known"] = earnings_date_known

    float_estimated = bool(market.get("float_estimated"))
    if market.get("float_shares") is None:
        gaps["float"] = "float unknown (no Yahoo float and no SEC shares outstanding)"
    elif float_estimated:
        gaps["float"] = "float estimated from SEC shares outstanding (Yahoo float missing); the true float is smaller"

    applicability = forensic_applicability(
        sec.get("sic"), (fundamentals or {}).get("ttm_revenue"), market.get("sector"), market.get("industry"))

    return {
        "sec": sec_block,
        "fundamentals": fundamentals,
        "fundamentals_status": fundamentals_status,
        "dilution": dilution,
        "short_interest": short_interest,
        "ats_footprint": record.get("ats_footprint") or None,
        "lazy_prices": sec.get("lazy_prices") or record.get("lazy_prices") or None,
        "earnings": earnings,
        "earnings_date_known": earnings_date_known,
        "eps_revision_known": bool(earnings.get("eps_revision_known")),
        "float_estimated": float_estimated,
        "forensic_applicability": applicability,
        "pass1": record.get("pass1"),
        "data_gaps": gaps,
    }
