"""SEC EDGAR REST API client, rate limiter, Form 4 / 8-K / S-3 / XBRL parsers."""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import requests

from src.config import get_sec_user_agent

# 2.02 (results of operations) is any earnings release, good or bad, and 8.01 (other events) is any press release:
# neither has a sign of its own (fork Part B bug 3, 2026-12-10). classify_8k_items marks them EARNINGS / UNSIGNED and
# sign_events_by_reaction signs them by how the stock moved after the filing (not by a later, unrelated gap).
POSITIVE_8K_ITEMS = {"1.01"}
EARNINGS_8K_ITEMS = {"2.02"}
UNSIGNED_8K_ITEMS = {"8.01"}
REACTION_THRESHOLD = 0.03  # a move of 3% or more from the close before the filing signs the event
# 1.03 bankruptcy, 2.04 debt acceleration, 3.02 unregistered share sale (dilution) and 4.01 auditor change were
# NEUTRAL in Ted's set, so a filing pairing 1.01 with 3.02 read as POSITIVE (review of his code, 2026-12-10).
NEGATIVE_8K_ITEMS = {"1.02", "1.03", "2.04", "2.06", "3.01", "3.02", "4.01", "4.02"}
DILUTION_FORMS = {"S-3", "S-3ASR", "S-3/A", "424B5", "F-3", "F-3ASR"}


class TokenBucketRateLimiter:
    """Thread-safe token bucket enforcing SEC EDGAR <= 8 requests/sec fair-access policy."""

    def __init__(self, rate_per_sec: float = 8.0, capacity: float | None = None) -> None:
        if rate_per_sec <= 0 or rate_per_sec > 10.0:
            raise ValueError("SEC EDGAR rate_per_sec must be in (0, 10].")
        self.rate = float(rate_per_sec)
        self.capacity = float(capacity if capacity is not None else max(1.0, rate_per_sec))
        self._tokens = self.capacity
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_refill
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                self._last_refill = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait_seconds = (tokens - self._tokens) / self.rate
            time.sleep(max(wait_seconds, 0.005))


@dataclass
class Form4Transaction:
    insider_name: str
    insider_title: str
    is_director: bool
    is_officer: bool
    transaction_date: str
    transaction_code: str  # 'P' open-market purchase, 'S' sale, 'F' tax withholding, etc.
    shares: float
    price: float
    value_usd: float
    is_10b5_1: bool
    filing_url: str = ""
    is_tax_withholding: bool = False
    is_discretionary: bool = True
    footnote_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EightKEvent:
    filing_date: str
    items: list[str]
    sentiment: str  # "POSITIVE" | "NEGATIVE" | "MIXED" | "EARNINGS" | "UNSIGNED" | "NEUTRAL"
    filing_url: str = ""
    sentiment_basis: str = ""  # set by sign_events_by_reaction for EARNINGS / UNSIGNED events
    reaction_return: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DilutionShelfStatus:
    has_active_shelf_90d: bool = False
    recent_forms: list[str] = field(default_factory=list)
    most_recent_date: str | None = None
    filing_urls: list[str] = field(default_factory=list)
    baby_shelf_constrained: bool = False
    max_baby_shelf_capacity_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class XbrlFundamentals:
    ttm_revenue: float | None = None
    prior_ttm_revenue: float | None = None
    ttm_revenue_growth: float | None = None
    qoq_revenue_growth: float | None = None
    operating_cash_flow: float | None = None
    capex: float | None = None
    free_cash_flow: float | None = None
    net_income: float | None = None
    total_assets: float | None = None
    total_liabilities: float | None = None
    current_assets: float | None = None
    current_liabilities: float | None = None
    retained_earnings: float | None = None
    ebit: float | None = None
    ebitda: float | None = None
    cash_and_equivalents: float | None = None
    total_debt: float | None = None
    net_debt: float | None = None
    shares_outstanding: float | None = None
    derived_market_cap: float | None = None
    derived_enterprise_value: float | None = None
    accrual_ratio: float | None = None        # (Net Income - OCF) / Total Assets
    cash_runway_quarters: float | None = None  # (cash + short-term investments) / quarterly burn if OCF < 0
    altman_z: float | None = None
    # Added 2026-12-03 (model decision review items 2 and 15)
    short_term_investments: float | None = None  # short-term investments / marketable securities, same balance date
    liquid_assets: float | None = None           # cash + short-term investments: the runway and net-debt cash
    ttm_period_end: str | None = None            # end date of the trailing twelve months used for the flow figures
    ttm_method: str | None = None                # "4q" (last annual + YTD - prior YTD, or four quarters),
                                                 # "annual" (latest report is a 10-K) or "latest_filing" (fallback)
    latest_quarter_revenue: float | None = None
    latest_quarter_end: str | None = None
    latest_quarter_yoy_growth: float | None = None  # latest 3-month revenue vs the same quarter a year earlier

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _text(node: ET.Element | None, path: str, default: str = "") -> str:
    if node is None:
        return default
    el = node.find(path)
    if el is None or el.text is None:
        return default
    return el.text.strip()


def _float_val(node: ET.Element | None, path: str) -> float:
    raw = _text(node, path, "")
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return 0.0


_TAX_WITHHOLDING_RE = re.compile(
    r"tax\s+withhold|withhold(?:ing)?\s+tax|sell[\s-]to[\s-]cover|satisfy\s+tax|cover\s+tax"
    r"|tax\s+obligation|withhold(?:ing)?\s+obligation|mandatory\s+sale|automatic\s+sale"
    r"|non[\s-]discretionary|vesting\s+of\s+(?:restricted|rsu|psu)|pay\s+(?:the\s+)?tax",
    re.IGNORECASE,
)


def parse_form4_xml(xml_text: str, filing_url: str = "") -> list[Form4Transaction]:
    """Parse an SEC Form 4 XML document into structured transactions with 10b5-1 and tax-cover filtering."""
    root = ET.fromstring(xml_text)

    footnotes: dict[str, str] = {}
    for fn in root.findall(".//footnotes/footnote"):
        fid = fn.attrib.get("id", "")
        footnotes[fid] = re.sub(r"\s+", " ", "".join(fn.itertext())).strip()

    # Track which footnote IDs are explicitly referenced by any transaction
    referenced_fn_ids = {
        f.attrib.get("id", "")
        for f in root.findall(".//nonDerivativeTable/nonDerivativeTransaction//footnoteId")
    }
    unreferenced_fn_text = " ".join(
        text for fid, text in footnotes.items() if fid not in referenced_fn_ids
    ).lower()
    doc_has_unscoped_10b5_1 = bool(re.search(r"10b5-1|rule\s+10b5", unreferenced_fn_text))
    doc_has_unscoped_tax = bool(_TAX_WITHHOLDING_RE.search(unreferenced_fn_text))

    owner_name = _text(root, ".//reportingOwner/reportingOwnerId/rptOwnerName", "Unknown")
    rel = root.find(".//reportingOwner/reportingOwnerRelationship")
    is_director = _text(rel, "isDirector") in {"1", "true", "True"}
    is_officer = _text(rel, "isOfficer") in {"1", "true", "True"}
    title = _text(rel, "officerTitle", "Director" if is_director else "")

    txs: list[Form4Transaction] = []
    for tx in root.findall(".//nonDerivativeTable/nonDerivativeTransaction"):
        tx_date = _text(tx, "transactionDate/value")
        code = _text(tx, "transactionCoding/transactionCode").upper()
        shares = _float_val(tx, "transactionAmounts/transactionShares/value")
        price = _float_val(tx, "transactionAmounts/transactionPricePerShare/value")

        # Check transaction-specific footnote references for 10b5-1 and tax-withholding / sell-to-cover
        fn_ids = [f.attrib.get("id", "") for f in tx.findall(".//footnoteId")]
        tx_fn_raw = " ".join(footnotes.get(fid, "") for fid in fn_ids if footnotes.get(fid)).strip()
        tx_fn_text = tx_fn_raw.lower()
        is_10b5_1 = bool(re.search(r"10b5-1|rule\s+10b5", tx_fn_text)) or doc_has_unscoped_10b5_1

        # Also respect SEC Form 4 XML <aff10b5One> flag (introduced 2023)
        if _text(root, ".//aff10b5One") in {"1", "true", "True"}:
            is_10b5_1 = True

        is_tax_withholding = (
            code == "F"
            or bool(_TAX_WITHHOLDING_RE.search(tx_fn_text))
            or (code in {"S", "F"} and not fn_ids and doc_has_unscoped_tax)
        )
        is_discretionary = code in {"P", "S"} and not is_10b5_1 and not is_tax_withholding

        txs.append(
            Form4Transaction(
                insider_name=owner_name,
                insider_title=title,
                is_director=is_director,
                is_officer=is_officer,
                transaction_date=tx_date,
                transaction_code=code,
                shares=shares,
                price=price,
                value_usd=round(shares * price, 2),
                is_10b5_1=is_10b5_1,
                filing_url=filing_url,
                is_tax_withholding=is_tax_withholding,
                is_discretionary=is_discretionary,
                footnote_excerpt=tx_fn_raw[:180],
            )
        )
    return txs


def classify_8k_items(items: list[str]) -> str:
    """Classify 8-K item codes into POSITIVE / NEGATIVE / MIXED / EARNINGS / UNSIGNED / NEUTRAL.

    EARNINGS: an earnings release (2.02) with no other signed item. UNSIGNED: an other-events release (8.01) with no
    other signed item. Ingest signs both by the price reaction after the filing (sign_events_by_reaction)."""
    normalized = {str(i).strip() for i in items if str(i).strip()}
    has_pos = bool(normalized & POSITIVE_8K_ITEMS)
    has_neg = bool(normalized & NEGATIVE_8K_ITEMS)
    if has_pos and has_neg:
        return "MIXED"
    if has_neg:
        return "NEGATIVE"
    if has_pos:
        return "POSITIVE"
    if normalized & EARNINGS_8K_ITEMS:
        return "EARNINGS"
    if normalized & UNSIGNED_8K_ITEMS:
        return "UNSIGNED"
    return "NEUTRAL"


def sign_events_by_reaction(
    events: list[dict[str, Any]],
    recent_ohlc: list[dict[str, Any]] | None,
    threshold: float = REACTION_THRESHOLD,
) -> list[dict[str, Any]]:
    """Sign EARNINGS / UNSIGNED 8-K events (in place) by the stock's move after the filing.

    prior = the last completed session dated before the filing; after = the first two sessions dated on or after it.
    reaction = close of the last `after` session / prior close - 1. +threshold or more is POSITIVE, -threshold or less
    is NEGATIVE, otherwise NEUTRAL. With no session since the filing the event keeps its label and says why.
    """
    bars = sorted((b for b in (recent_ohlc or []) if b.get("date") and b.get("close")), key=lambda b: str(b["date"]))
    for ev in events:
        if ev.get("sentiment") not in ("EARNINGS", "UNSIGNED"):
            continue
        fdate = str(ev.get("filing_date") or "")[:10]
        prior = [b for b in bars if str(b["date"])[:10] < fdate]
        after = [b for b in bars if str(b["date"])[:10] >= fdate][:2]
        if not prior or not after:
            ev["sentiment_basis"] = ("no completed session since the filing" if not after
                                     else "no price before the filing to compare with")
            ev["reaction_return"] = None
            continue
        ret = float(after[-1]["close"]) / float(prior[-1]["close"]) - 1.0
        ev["reaction_return"] = round(ret, 4)
        ev["sentiment"] = "POSITIVE" if ret >= threshold else ("NEGATIVE" if ret <= -threshold else "NEUTRAL")
        ev["sentiment_basis"] = (f"stock moved {ret * 100:+.1f}% from the close before the filing to "
                                 f"{str(after[-1]['date'])[:10]}")
        ev["signed_by"] = "reaction"
    return events


def evaluate_baby_shelf(
    public_float_usd: float | None,
    has_active_shelf: bool,
    baby_shelf_threshold: float = 75_000_000.0,
) -> tuple[bool, float | None]:
    """Evaluate SEC Form S-3 baby-shelf rule (General Instruction I.B.6).

    Issuers with public float < $75M are capped at selling <= 1/3 of public float
    in primary S-3 offerings over any trailing 12-month period.
    """
    if not has_active_shelf or public_float_usd is None or public_float_usd <= 0:
        return False, None
    if public_float_usd < baby_shelf_threshold:
        return True, round(public_float_usd / 3.0, 2)
    return False, None


def _latest_fact_series(
    us_gaap: dict[str, Any],
    tag_candidates: list[str],
    unit: str = "USD",
    forms: set[str] | None = None,
    newest: bool = False,
) -> list[dict[str, Any]]:
    """Extract sorted fact entries for the first matching XBRL tag (newest=True: the tag with the newest period)."""
    allowed_forms = forms or {"10-K", "10-Q"}
    found: list[list[dict[str, Any]]] = []
    for tag in tag_candidates:
        node = us_gaap.get(tag)
        if not node:
            continue
        entries = node.get("units", {}).get(unit, [])
        filtered = [
            e for e in entries
            if e.get("form") in allowed_forms and e.get("val") is not None and e.get("end")
        ]
        if filtered:
            filtered.sort(key=lambda e: (e.get("end", ""), e.get("filed", "")))
            if not newest:
                return filtered
            found.append(filtered)
    if found:
        # Companies switch tags (e.g. Revenues -> RevenueFromContract...): use the tag with the newest period, the
        # first-listed tag winning a tie. ARVN's first revenue tag stopped in 2021 (live probe 2026-12-03).
        return max(enumerate(found), key=lambda x: (x[1][-1].get("end", ""), -x[0]))[1]
    return []


def _iso(s: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def _dedupe_periods(entries: list[dict[str, Any]]) -> list[tuple[dt.date, dt.date, float]]:
    """One value per (start, end) duration: the most recently filed one (a restatement replaces the original).
    companyfacts repeats each period in every later filing that shows it as a comparative."""
    best: dict[tuple[dt.date, dt.date], tuple[str, float]] = {}
    for e in entries:
        s, en = _iso(e.get("start")), _iso(e.get("end"))
        if s is None or en is None or e.get("val") is None:
            continue
        filed = str(e.get("filed", ""))
        if (s, en) not in best or filed >= best[(s, en)][0]:
            best[(s, en)] = (filed, float(e["val"]))
    return [(s, en, v) for (s, en), (_f, v) in best.items()]


def _near(a: dt.date, b: dt.date, tol: int = 12) -> bool:
    return abs((a - b).days) <= tol


def _dur(p: tuple[dt.date, dt.date, float]) -> int:
    return (p[1] - p[0]).days


def _ttm_ending(periods: list[tuple[dt.date, dt.date, float]], end: dt.date) -> tuple[float | None, str | None]:
    """Twelve-month value ending near `end`: an annual figure; else last annual + current YTD - prior-year YTD
    (the YTD may be a single quarter); else four discrete quarters. (None, None) when the filings don't allow it.
    The 12-day tolerances absorb 52/53-week fiscal years."""
    annual = [p for p in periods if 350 <= _dur(p) <= 380 and _near(p[1], end)]
    if annual:
        return max(annual, key=lambda p: p[1])[2], "annual"
    for ytd in sorted((p for p in periods if 75 <= _dur(p) < 350 and _near(p[1], end)), key=_dur, reverse=True):
        fy = [p for p in periods if 350 <= _dur(p) <= 380 and _near(p[1], ytd[0] - dt.timedelta(days=1))]
        prior = [p for p in periods if abs(_dur(p) - _dur(ytd)) <= 12 and _near(p[1], ytd[1] - dt.timedelta(days=365))]
        if fy and prior:
            return fy[0][2] + ytd[2] - prior[0][2], "4q"
    quarters = [p for p in periods if 75 <= _dur(p) <= 100]
    picked = []
    for k in range(4):
        hit = [p for p in quarters if _near(p[1], end - dt.timedelta(days=91 * k), 15)]
        if not hit:
            break
        picked.append(hit[0][2])
    if len(picked) == 4:
        return sum(picked), "4q"
    return None, None


def ttm_flow(entries: list[dict[str, Any]]) -> tuple[float | None, float | None, str | None, str | None]:
    """(ttm, prior-year ttm, period end ISO, method) for a flow tag (revenue, OCF, net income ...) from the last four
    quarterly reports, so a company whose last 10-K is a year old is measured on current figures."""
    periods = _dedupe_periods(entries)
    if not periods:
        return None, None, None, None
    for end in sorted({p[1] for p in periods}, reverse=True)[:4]:
        val, method = _ttm_ending(periods, end)
        if val is not None:
            prior, _ = _ttm_ending(periods, end - dt.timedelta(days=365))
            return val, prior, end.isoformat(), method
    return None, None, None, None


def _quarter_figures(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Latest discrete (3-month) quarter, its QoQ change and its change vs the same quarter a year earlier.
    Only 3-month durations count: 10-Q facts also carry 6- and 9-month YTD values that must not be compared."""
    qs = sorted((p for p in _dedupe_periods(entries) if 75 <= _dur(p) <= 100), key=lambda p: p[1])
    out: dict[str, Any] = {"latest": None, "end": None, "qoq": None, "yoy": None}
    if not qs:
        return out
    last = qs[-1]
    out.update(latest=last[2], end=last[1].isoformat())
    prev = [p for p in qs if _near(p[1], last[1] - dt.timedelta(days=91), 15)]
    if prev and prev[-1][2] != 0:
        out["qoq"] = (last[2] - prev[-1][2]) / abs(prev[-1][2])
    yago = [p for p in qs if _near(p[1], last[1] - dt.timedelta(days=365))]
    if yago and yago[-1][2] != 0:
        out["yoy"] = (last[2] - yago[-1][2]) / abs(yago[-1][2])
    return out


def _latest_annual_or_quarterly(entries: list[dict[str, Any]], annual_only: bool = False) -> float | None:
    if not entries:
        return None
    if annual_only:
        fy = [e for e in entries if e.get("form") == "10-K" or e.get("fp") == "FY"]
        if fy:
            return float(fy[-1]["val"])
    return float(entries[-1]["val"])


def extract_xbrl_fundamentals(
    companyfacts: dict[str, Any],
    market_cap: float | None = None,
    ref_price: float | None = None,
) -> XbrlFundamentals:
    """Compute key fundamental, accrual, runway, and Altman Z metrics from XBRL companyfacts."""
    facts = companyfacts.get("facts", {})
    us_gaap = facts.get("us-gaap", {})
    dei = facts.get("dei", {})

    shares_entries = _latest_fact_series(
        dei, ["EntityCommonStockSharesOutstanding"], unit="shares"
    ) or _latest_fact_series(
        us_gaap,
        ["CommonStockSharesOutstanding", "WeightedAverageNumberOfDilutedSharesOutstanding"],
        unit="shares",
    )
    shares_outstanding = _latest_annual_or_quarterly(shares_entries)
    derived_mcap = (
        round(shares_outstanding * ref_price, 2)
        if (shares_outstanding is not None and shares_outstanding > 0 and ref_price is not None and ref_price > 0)
        else None
    )
    effective_mcap = market_cap if (market_cap is not None and market_cap > 0) else derived_mcap

    # Revenue: the periods of all three tags together (each period once, the first-listed tag first), because filers
    # mix them: ARVN's last annual is under Revenues and its 2026 quarters under RevenueFromContract... (live probe
    # 2026-12-03), and neither tag alone gives a trailing twelve months.
    rev_entries: list[dict[str, Any]] = []
    claimed: set[tuple[Any, Any]] = set()
    for tag in ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"):
        ents = _latest_fact_series(us_gaap, [tag])
        rev_entries += [e for e in ents if (e.get("start"), e.get("end")) not in claimed]
        claimed |= {(e.get("start"), e.get("end")) for e in ents}
    rev_entries.sort(key=lambda e: (e.get("end", ""), e.get("filed", "")))
    ocf_entries = _latest_fact_series(us_gaap, ["NetCashProvidedByUsedInOperatingActivities"])
    capex_entries = _latest_fact_series(
        us_gaap,
        [
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "CapitalExpendituresIncurredButNotYetPaid",
        ],
    )
    ni_entries = _latest_fact_series(us_gaap, ["NetIncomeLoss", "ProfitLoss"], newest=True)
    assets_entries = _latest_fact_series(us_gaap, ["Assets"])
    liab_entries = _latest_fact_series(us_gaap, ["Liabilities"])
    curr_assets_entries = _latest_fact_series(us_gaap, ["AssetsCurrent"])
    curr_liab_entries = _latest_fact_series(us_gaap, ["LiabilitiesCurrent"])
    ret_earn_entries = _latest_fact_series(us_gaap, ["RetainedEarningsAccumulatedDeficit"])
    ebit_entries = _latest_fact_series(us_gaap, ["OperatingIncomeLoss"])
    da_entries = _latest_fact_series(
        us_gaap,
        ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization"],
        newest=True,
    )
    cash_entries = _latest_fact_series(
        us_gaap,
        [
            "CashAndCashEquivalentsAtCarryingValue",
            "CashCashEquivalentsAndShortTermInvestments",
        ],
    )
    combined_cash_entries = _latest_fact_series(us_gaap, ["CashCashEquivalentsAndShortTermInvestments"])
    # Aggregates (each already includes the components below), in order of preference; the components are separate
    # classifications of debt securities and add up.
    sti_aggregate_tags = ["ShortTermInvestments", "MarketableSecuritiesCurrent"]
    sti_component_tags = [
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
        "HeldToMaturitySecuritiesCurrent",
    ]
    debt_long = _latest_fact_series(us_gaap, ["LongTermDebtNoncurrent", "LongTermDebt"])
    debt_short = _latest_fact_series(us_gaap, ["DebtCurrent", "ShortTermBorrowings", "LongTermDebtCurrent"])

    # Trailing twelve months from the last four quarterly reports (10-Q YTD + last 10-K); the old last-two-annuals
    # figure (up to 15 months stale) is kept only as the fallback when the filings don't allow a TTM.
    ttm_rev, prior_ttm_rev, ttm_end, ttm_method = ttm_flow(rev_entries)
    if ttm_rev is None:
        fy_revs = [e for e in rev_entries if e.get("form") == "10-K" or e.get("fp") == "FY"]
        ttm_rev = float(fy_revs[-1]["val"]) if fy_revs else _latest_annual_or_quarterly(rev_entries)
        prior_ttm_rev = float(fy_revs[-2]["val"]) if len(fy_revs) >= 2 else None
        ttm_end = str(fy_revs[-1]["end"]) if fy_revs else None
        ttm_method = "latest_filing" if ttm_rev is not None else None
    ttm_rev_growth = (
        (ttm_rev - prior_ttm_rev) / abs(prior_ttm_rev)
        if ttm_rev is not None and prior_ttm_rev not in (None, 0)
        else None
    )
    q_fig = _quarter_figures(rev_entries)
    qoq_rev_growth = q_fig["qoq"]

    def _flow(entries: list[dict[str, Any]]) -> float | None:
        val = ttm_flow(entries)[0]
        return val if val is not None else _latest_annual_or_quarterly(entries, annual_only=True)

    ocf = _flow(ocf_entries)
    capex = _flow(capex_entries)
    fcf = (ocf - abs(capex)) if (ocf is not None and capex is not None) else ocf

    net_income = _flow(ni_entries)
    total_assets = _latest_annual_or_quarterly(assets_entries)
    total_liabilities = _latest_annual_or_quarterly(liab_entries)
    current_assets = _latest_annual_or_quarterly(curr_assets_entries)
    current_liabilities = _latest_annual_or_quarterly(curr_liab_entries)
    retained_earnings = _latest_annual_or_quarterly(ret_earn_entries)
    ebit = _flow(ebit_entries)
    da = _flow(da_entries)
    ebitda = (ebit + abs(da)) if (ebit is not None and da is not None) else ebit
    cash = _latest_annual_or_quarterly(cash_entries)

    # Runway / net-debt cash includes short-term investments and marketable securities on the same balance date
    # (a biotech holding most of its money in T-bills is not out of cash). The investment tags overlap, so each
    # dollar is counted once: the first aggregate tag reported on that date, else the sum of the mutually exclusive
    # components. The combined cash+investments tag is used only when it carries the latest balance date.
    sti = None
    liquid = cash
    cash_only_entries = _latest_fact_series(us_gaap, ["CashAndCashEquivalentsAtCarryingValue"])
    cash_only_end = cash_only_entries[-1].get("end") if cash_only_entries else None
    combined_end = combined_cash_entries[-1].get("end") if combined_cash_entries else None
    if combined_cash_entries and (cash_only_end is None or combined_end >= cash_only_end):
        liquid = float(combined_cash_entries[-1]["val"])
        if cash_only_end == combined_end:
            sti = max(liquid - float(cash_only_entries[-1]["val"]), 0.0)
    elif cash_only_entries:
        cash_now = float(cash_only_entries[-1]["val"])

        def _on_date(tag: str) -> float | None:
            same_day = [e for e in _latest_fact_series(us_gaap, [tag]) if e.get("end") == cash_only_end]
            return float(same_day[-1]["val"]) if same_day else None

        for tag in sti_aggregate_tags:
            sti = _on_date(tag)
            if sti is not None:
                break
        if sti is None:
            parts = [v for v in (_on_date(t) for t in sti_component_tags) if v is not None]
            sti = sum(parts) if parts else None
        liquid = cash_now + (sti or 0.0)

    lt_debt_val = _latest_annual_or_quarterly(debt_long) or 0.0
    st_debt_val = _latest_annual_or_quarterly(debt_short) or 0.0
    total_debt = (lt_debt_val + st_debt_val) if (debt_long or debt_short) else None
    net_debt = (total_debt - liquid) if (total_debt is not None and liquid is not None) else None
    derived_ev = (
        round(effective_mcap + (net_debt or 0.0), 2)
        if effective_mcap is not None
        else None
    )

    accrual_ratio = None
    if net_income is not None and ocf is not None and total_assets not in (None, 0):
        accrual_ratio = (net_income - ocf) / total_assets

    cash_runway_quarters = None
    if liquid is not None and ocf is not None and ocf < 0:
        quarterly_burn = abs(ocf) / 4.0
        if quarterly_burn > 0:
            cash_runway_quarters = liquid / quarterly_burn

    altman_z = None
    if (
        total_assets not in (None, 0)
        and total_liabilities not in (None, 0)
        and current_assets is not None
        and current_liabilities is not None
        and retained_earnings is not None
        and ebit is not None
        and ttm_rev is not None
        and effective_mcap is not None
    ):
        wc = current_assets - current_liabilities
        altman_z = (
            1.2 * (wc / total_assets)
            + 1.4 * (retained_earnings / total_assets)
            + 3.3 * (ebit / total_assets)
            + 0.6 * (effective_mcap / total_liabilities)
            + 1.0 * (ttm_rev / total_assets)
        )

    return XbrlFundamentals(
        ttm_revenue=ttm_rev,
        prior_ttm_revenue=prior_ttm_rev,
        ttm_revenue_growth=ttm_rev_growth,
        qoq_revenue_growth=qoq_rev_growth,
        operating_cash_flow=ocf,
        capex=capex,
        free_cash_flow=fcf,
        net_income=net_income,
        total_assets=total_assets,
        total_liabilities=total_liabilities,
        current_assets=current_assets,
        current_liabilities=current_liabilities,
        retained_earnings=retained_earnings,
        ebit=ebit,
        ebitda=ebitda,
        cash_and_equivalents=cash,
        total_debt=total_debt,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
        derived_market_cap=derived_mcap,
        derived_enterprise_value=derived_ev,
        accrual_ratio=accrual_ratio,
        cash_runway_quarters=cash_runway_quarters,
        altman_z=altman_z,
        short_term_investments=sti,
        liquid_assets=liquid,
        ttm_period_end=ttm_end,
        ttm_method=ttm_method,
        latest_quarter_revenue=q_fig["latest"],
        latest_quarter_end=q_fig["end"],
        latest_quarter_yoy_growth=q_fig["yoy"],
    )


# Forensic-flag sector applicability (model decision -- 2026-12-03, review item 2; Ted's critic rule "drop bank Altman Z
# or biotech XBRL false positives"). By SEC SIC code first, Yahoo sector/industry as the fallback:
# - Financials (SIC 6000-6499: banks, credit, brokers, insurers): Altman Z, the accrual ratio and cash runway do not
#   apply. Their operating cash flow carries lending, deposit and trading flows, and leverage is the business model.
# - REITs (SIC 6798) and real-estate operators (6500-6553): Altman Z does not apply (asset-heavy, levered by design);
#   accrual and runway still apply.
# - Pre-revenue drug developers (SIC 2834/2835/2836/8731 with TTM revenue under $50M or none): Altman Z does not apply
#   (no sales and an accumulated deficit score every one "distressed"), and the accrual ratio does not apply (non-cash
#   warrant and derivative fair-value gains, and upfront collaboration payments, swing net income away from cash flow).
#   Cash runway with an active shelf is the flag that fits them.
FINANCIAL_SIC = range(6000, 6500)
REAL_ESTATE_SIC = set(range(6500, 6554)) | {6798}
BIOTECH_SIC = {2834, 2835, 2836, 8731}
BIOTECH_MIN_REVENUE = 50_000_000.0


def forensic_applicability(
    sic: Any,
    ttm_revenue: float | None,
    yahoo_sector: str | None = None,
    yahoo_industry: str | None = None,
) -> dict[str, Any]:
    """Which forensic short flags apply to this company: {"group", "altman_z", "accrual", "runway", "basis"}."""
    try:
        code = int(str(sic).strip()) if sic not in (None, "") else None
    except ValueError:
        code = None
    ind = (yahoo_industry or "").lower()
    sec_ = (yahoo_sector or "").lower()
    group = "general"
    basis = f"SIC {code}" if code is not None else "no SIC code"
    if code is not None:
        if code in FINANCIAL_SIC:
            group = "financial"
        elif code in REAL_ESTATE_SIC:
            group = "real_estate"
        elif code in BIOTECH_SIC:
            group = "biotech"
    elif sec_ or ind:
        basis = f"Yahoo sector {yahoo_sector!r} / industry {yahoo_industry!r}"
        if "reit" in ind or sec_ == "real estate":
            group = "real_estate"
        elif sec_ == "financial services" or any(w in ind for w in ("bank", "insurance", "capital markets", "credit")):
            group = "financial"
        elif "biotech" in ind or "drug manufacturers - specialty" in ind:
            group = "biotech"
    pre_revenue = ttm_revenue is None or ttm_revenue < BIOTECH_MIN_REVENUE
    if group == "biotech" and not pre_revenue:
        group = "biotech_commercial"
    rules = {
        "financial": (False, False, False),
        "real_estate": (False, True, True),
        "biotech": (False, False, True),
    }
    altman, accrual, runway = rules.get(group, (True, True, True))
    return {"group": group, "altman_z": altman, "accrual": accrual, "runway": runway, "basis": basis}


class SecAccessBlocked(RuntimeError):
    """SEC EDGAR refused repeated requests this run; further calls fail fast."""


class SecEdgarClient:
    """Rate-limited SEC EDGAR REST client (<= 8 req/sec)."""

    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
    COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

    def __init__(
        self,
        user_agent: str | None = None,
        rate_per_sec: float = 8.0,
        timeout: float = 15.0,
        cik_cache_path: Path | None = None,
        frames_cache_dir: Path | None = None,
        research_cache: Any = None,
        catalyst_store: Any = None,
    ) -> None:
        # Saved copy of the SEC ticker list: written on each good download, read when a download fails (14 days max)
        self.cik_cache_path = cik_cache_path
        self.frames_cache_dir = Path(frames_cache_dir) if frames_cache_dir else None
        self.research_cache = research_cache
        self.catalyst_store = catalyst_store
        self.cik_map_source: str | None = None
        self.user_agent = user_agent or get_sec_user_agent()
        self.limiter = TokenBucketRateLimiter(rate_per_sec=rate_per_sec)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.max_redirects = 0
        self.session.headers.update({"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"})
        self._cik_map: dict[str, int] | None = None
        self._consecutive_403 = 0
        self._blocked = False

    # Fork Part B bug 4: a 429 / 503 got no pause and the loop kept firing (which can lengthen an SEC block), and one
    # error in the ticker map ended the whole ingest. Now: one retry after a pause on 429 / 503 (honouring
    # Retry-After up to 30 s), and after MAX_403 refusals in a row every later SEC call fails fast.
    RETRY_STATUSES = (429, 503)
    RETRY_PAUSE_SEC = 5.0
    MAX_403 = 3

    def _get(self, url: str) -> requests.Response:
        if self._blocked:
            raise SecAccessBlocked("SEC calls stopped for this run after repeated 403 responses")
        for attempt in (1, 2):
            self.limiter.acquire()
            resp = self.session.get(url, timeout=self.timeout)
            if 300 <= getattr(resp, "status_code", 200) < 400:
                raise requests.TooManyRedirects("Redirects disabled for SEC EDGAR requests")
            if resp.status_code in self.RETRY_STATUSES and attempt == 1:
                try:
                    pause = min(float(resp.headers.get("Retry-After") or self.RETRY_PAUSE_SEC), 30.0)
                except ValueError:
                    pause = self.RETRY_PAUSE_SEC
                time.sleep(pause)
                continue
            if resp.status_code == 403:
                self._consecutive_403 += 1
                if self._consecutive_403 >= self.MAX_403:
                    self._blocked = True
                    print(f"warning: SEC EDGAR refused {self._consecutive_403} requests in a row (403); stopping SEC "
                          f"calls for this run. Check SEC_USER_AGENT ({self.user_agent!r}).", file=sys.stderr)
            else:
                self._consecutive_403 = 0
            resp.raise_for_status()
            return resp
        resp.raise_for_status()
        return resp

    def get_ticker_cik_map(self) -> dict[str, int]:
        if self._cik_map is None:
            try:
                data = self._get(self.TICKERS_URL).json()
            except Exception as exc:  # an SEC hiccup must not end the whole ingest
                saved = self._load_saved_cik_map()
                if saved is not None:
                    fetched, mapping = saved
                    print(f"warning: SEC ticker list not loaded ({type(exc).__name__}); using the copy saved "
                          f"{fetched}", file=sys.stderr)
                    self.cik_map_source = f"saved copy {fetched}"
                    self._cik_map = mapping
                    return self._cik_map
                print(f"warning: SEC ticker map not loaded ({type(exc).__name__}: {exc}); "
                      "SEC filings are unavailable for this run", file=sys.stderr)
                self.cik_map_source = "unavailable"
                return {}  # not cached: a later call retries
            self._cik_map = {
                str(entry["ticker"]).upper(): int(entry["cik_str"])
                for entry in data.values()
                if "ticker" in entry and "cik_str" in entry
            }
            self.cik_map_source = "live"
            self._save_cik_map(self._cik_map)
        return self._cik_map

    SAVED_CIK_MAP_MAX_AGE_DAYS = 14

    def _save_cik_map(self, mapping: dict[str, int]) -> None:
        if not self.cik_cache_path or not mapping:
            return
        try:
            path = Path(self.cik_cache_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps({"fetched": dt.date.today().isoformat(), "map": mapping}), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            print(f"warning: could not save the SEC ticker list ({type(exc).__name__})", file=sys.stderr)

    def _load_saved_cik_map(self) -> tuple[str, dict[str, int]] | None:
        if not self.cik_cache_path:
            return None
        try:
            raw = json.loads(Path(self.cik_cache_path).read_text(encoding="utf-8"))
            fetched = dt.date.fromisoformat(str(raw["fetched"]))
            mapping = {str(k).upper(): int(v) for k, v in raw["map"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        if (dt.date.today() - fetched).days > self.SAVED_CIK_MAP_MAX_AGE_DAYS or not mapping:
            return None
        return fetched.isoformat(), mapping

    def fetch_submissions(self, cik: int) -> dict[str, Any]:
        return self._get(self.SUBMISSIONS_URL.format(cik=cik)).json()

    def fetch_companyfacts(self, cik: int) -> dict[str, Any]:
        return self._get(self.COMPANYFACTS_URL.format(cik=cik)).json()

    def fetch_ticker_sec_profile(
        self,
        ticker: str,
        as_of: dt.date,
        market_cap: float | None = None,
        ref_price: float | None = None,
        public_float_usd: float | None = None,
        dilution_lookback_days: int = 90,
        max_form4_xmls: int = 6,
    ) -> dict[str, Any]:
        """Collect Form 4, 8-K, S-3/424B5 dilution status, and XBRL fundamentals for a ticker."""
        cik_map = self.get_ticker_cik_map()
        cik = cik_map.get(ticker.upper())
        def _empty(has_filings: bool | None, status: str) -> dict[str, Any]:
            return {
                "cik": cik,
                "has_sec_filings": has_filings,
                "has_recent_24h_filing": False,
                "sic": None,
                "sic_description": None,
                "form4_transactions": [],
                "eight_k_events": [],
                "dilution": DilutionShelfStatus().to_dict(),
                "fundamentals": XbrlFundamentals().to_dict(),
                "sec_urls": [],
                "sec_status": status,
                "form4_status": status,
                "fundamentals_status": status,
            }

        if cik is None:
            if not cik_map:  # the ticker list itself failed: unknown, not "no filings"
                return _empty(None, "SEC ticker list not loaded")
            return _empty(False, "no SEC CIK for this ticker")
        try:
            sub = self.fetch_submissions(cik)
        except Exception as exc:  # one failed SEC read leaves this ticker unknown, never stops the whole ingest
            # None (not False) so the universe gate does not reject it as "no SEC filings"
            return _empty(None, f"SEC submissions fetch failed: {type(exc).__name__}")
        recent = sub.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])
        items_list = recent.get("items", [])

        eight_k_events: list[EightKEvent] = []
        form4_txs: list[Form4Transaction] = []
        dilution_forms_found: list[str] = []
        dilution_urls: list[str] = []
        most_recent_dilution: str | None = None
        sec_urls: list[str] = []
        has_recent_24h = False

        cutoff_14d = as_of - dt.timedelta(days=14)
        cutoff_90d = as_of - dt.timedelta(days=dilution_lookback_days)
        cutoff_24h = as_of - dt.timedelta(days=1)

        form4_fetched = 0
        form4_in_window = 0
        form4_errors = 0
        latest_10qk_acc = ""
        earnings_8k_rows: list[dict[str, Any]] = []
        for idx, form in enumerate(forms):
            fdate_str = dates[idx] if idx < len(dates) else ""
            try:
                fdate = dt.date.fromisoformat(fdate_str)
            except ValueError:
                continue

            acc = accessions[idx] if idx < len(accessions) else ""
            acc_nodash = acc.replace("-", "")
            pdoc = primary_docs[idx] if idx < len(primary_docs) else ""
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{pdoc}" if acc_nodash and pdoc else ""

            if not latest_10qk_acc and form.upper() in {"10-Q", "10-K", "10-Q/A", "10-K/A"} and acc:
                latest_10qk_acc = acc

            if form in {"8-K", "8-K/A"}:
                raw_items_all = items_list[idx] if idx < len(items_list) else []
                if isinstance(raw_items_all, str):
                    raw_items_all = [x.strip() for x in raw_items_all.split(",") if x.strip()]
                if "2.02" in raw_items_all and len(earnings_8k_rows) < 6:
                    earnings_8k_rows.append(
                        {"period_date": fdate_str, "report_date": fdate_str, "source": "sec_8k_2.02"}
                    )
                if fdate >= cutoff_14d:
                    ev = EightKEvent(
                        filing_date=fdate_str,
                        items=list(raw_items_all),
                        sentiment=classify_8k_items(list(raw_items_all)),
                        filing_url=url,
                    )
                    eight_k_events.append(ev)
                    if url:
                        sec_urls.append(url)
                    if fdate >= cutoff_24h:
                        has_recent_24h = True

            elif form == "4" and fdate >= cutoff_14d:
                form4_in_window += 1
                if fdate >= cutoff_24h:
                    has_recent_24h = True
                if form4_fetched + form4_errors < max_form4_xmls and url:
                    cached_f4 = self.research_cache.get_form4(acc) if (self.research_cache and acc) else None
                    if cached_f4 is not None:
                        try:
                            form4_txs.extend(Form4Transaction(**row) for row in cached_f4)
                            sec_urls.append(url)
                            form4_fetched += 1
                            continue
                        except TypeError:
                            pass
                    # Strip XSLT prefix (e.g. xslF345X05/form4.xml -> form4.xml) to fetch raw XML
                    raw_doc = pdoc.split("/")[-1]
                    raw_xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{raw_doc}"
                    try:
                        xml_resp = self._get(raw_xml_url)
                        parsed = parse_form4_xml(xml_resp.text, filing_url=url)
                        form4_txs.extend(parsed)
                        if self.research_cache and acc:
                            self.research_cache.put_form4(acc, url, [t.to_dict() for t in parsed])
                        sec_urls.append(url)
                        form4_fetched += 1
                    except Exception:
                        form4_errors += 1

            elif form.upper() in DILUTION_FORMS and fdate >= cutoff_90d:
                dilution_forms_found.append(form.upper())
                if most_recent_dilution is None or fdate_str > most_recent_dilution:
                    most_recent_dilution = fdate_str
                if url:
                    dilution_urls.append(url)
                    sec_urls.append(url)

        if self.research_cache and earnings_8k_rows:
            self.research_cache.upsert_earnings(ticker, earnings_8k_rows)

        activist_stakes = None
        if self.catalyst_store is not None:
            from src.ingest.catalyst_intel import extract_and_cache_activist_stakes

            activist_stakes = extract_and_cache_activist_stakes(
                cik, ticker, sub, ref_date, self.catalyst_store
            )

        has_shelf = bool(dilution_forms_found)
        baby_constrained, baby_cap = evaluate_baby_shelf(public_float_usd, has_shelf)
        dilution = DilutionShelfStatus(
            has_active_shelf_90d=has_shelf,
            recent_forms=sorted(set(dilution_forms_found)),
            most_recent_date=most_recent_dilution,
            filing_urls=dilution_urls[:5],
            baby_shelf_constrained=baby_constrained,
            max_baby_shelf_capacity_usd=baby_cap,
        )

        fundamentals = XbrlFundamentals()
        fundamentals_status = "ok"
        cached_fund = (
            self.research_cache.get_companyfacts_fundamentals(cik, latest_10qk_acc)
            if (self.research_cache and latest_10qk_acc)
            else None
        )
        if cached_fund is not None:
            fundamentals = _refresh_fundamentals_market_ratios(cached_fund, market_cap=market_cap, ref_price=ref_price)
            if fundamentals.ttm_revenue is None and fundamentals.total_assets is None:
                fundamentals_status = "no usable XBRL figures in the company's filings"
        else:
            try:
                facts = self.fetch_companyfacts(cik)
                fundamentals = extract_xbrl_fundamentals(facts, market_cap=market_cap, ref_price=ref_price)
                if fundamentals.ttm_revenue is None and fundamentals.total_assets is None:
                    fundamentals_status = "no usable XBRL figures in the company's filings"
                elif self.research_cache and latest_10qk_acc:
                    self.research_cache.put_companyfacts_fundamentals(cik, latest_10qk_acc, fundamentals.to_dict())
            except Exception as exc:
                fundamentals_status = f"XBRL companyfacts fetch failed: {type(exc).__name__}"

        if form4_in_window == 0:
            form4_status = "no Form 4 filed in the last 14 days"
        else:
            form4_status = f"parsed {form4_fetched} of {form4_in_window} Form 4 filings from the last 14 days"
            if form4_errors:
                form4_status += f" ({form4_errors} could not be read)"
            if form4_fetched + form4_errors < form4_in_window:
                form4_status += f"; the older {form4_in_window - form4_fetched - form4_errors} were not read (cap {max_form4_xmls})"

        return {
            "cik": cik,
            "has_sec_filings": True,
            "has_recent_24h_filing": has_recent_24h,
            "sic": sub.get("sic") or None,
            "sic_description": sub.get("sicDescription") or None,
            "form4_transactions": [t.to_dict() for t in form4_txs],
            "eight_k_events": [e.to_dict() for e in eight_k_events],
            "dilution": dilution.to_dict(),
            "fundamentals": fundamentals.to_dict(),
            "activist_stakes": activist_stakes,
            "sec_urls": list(dict.fromkeys(sec_urls))[:10],
            "sec_status": "ok",
            "form4_status": form4_status,
            "form4_filings_in_window": form4_in_window,
            "form4_filings_parsed": form4_fetched,
            "fundamentals_status": fundamentals_status,
        }

    FRAMES_URL = "https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/USD/{period}.json"
    REVENUE_FRAME_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues")

    def fetch_revenue_growth_frames(self, as_of: dt.date) -> dict[int, dict[str, Any]]:
        """Latest reported calendar quarter's revenue for every SEC filer, with the same quarter a year earlier, from
        the XBRL frames API (one request per tag and quarter, about 4 in all). {cik: {period, revenue, prior, yoy}}.
        Feeds the fundamentals-first pre-screen, so a quiet growing company can reach enrichment without a price
        trigger. Empty dict on any failure (the price-trigger path still runs)."""
        period = latest_reported_calendar_quarter(as_of)
        year, q = period
        out: dict[int, dict[str, Any]] = {}
        try:
            cur: dict[int, float] = {}
            prior: dict[int, float] = {}
            for tag in self.REVENUE_FRAME_TAGS:
                for (yy, sink) in ((year, cur), (year - 1, prior)):
                    period_key = f"CY{yy}Q{q}"
                    data = self._load_or_fetch_frame(tag, period_key, as_of, settled=(yy < year))
                    for row in data.get("data", []):
                        cik = row.get("cik")
                        if cik is not None and row.get("val") is not None and int(cik) not in sink:
                            sink[int(cik)] = float(row["val"])
        except Exception as exc:
            print(f"warning: SEC revenue frames unavailable: {type(exc).__name__}", file=sys.stderr)
            return {}
        for cik, rev in cur.items():
            p = prior.get(cik)
            out[cik] = {
                "period": f"CY{year}Q{q}",
                "revenue": rev,
                "prior_year_revenue": p,
                "yoy": ((rev - p) / abs(p)) if p not in (None, 0) else None,
            }
        return out

    def _load_or_fetch_frame(
        self,
        tag: str,
        period_key: str,
        as_of: dt.date,
        *,
        settled: bool = False,
        ttl_days: int = 7,
    ) -> dict[str, Any]:
        """Cache SEC XBRL frame JSONs on disk (7-day TTL for latest quarter; permanent for prior-year quarter)."""
        saved = self.frames_cache_dir / f"frame_{tag}_{period_key}.json" if self.frames_cache_dir else None
        if saved is not None and saved.exists():
            try:
                wrapper = json.loads(saved.read_text(encoding="utf-8"))
                fetched_str = str(wrapper.get("fetched") or "")
                payload = wrapper.get("payload")
                if isinstance(payload, dict):
                    if settled:
                        return payload
                    if fetched_str and (as_of - dt.date.fromisoformat(fetched_str[:10])).days <= ttl_days:
                        return payload
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass
        payload = self._get(self.FRAMES_URL.format(tag=tag, period=period_key)).json()
        if saved is not None and isinstance(payload, dict):
            try:
                saved.parent.mkdir(parents=True, exist_ok=True)
                tmp = saved.with_suffix(".json.tmp")
                tmp.write_text(json.dumps({"fetched": as_of.isoformat(), "payload": payload}), encoding="utf-8")
                tmp.replace(saved)
            except OSError:
                pass
        return payload


def _refresh_fundamentals_market_ratios(
    raw: dict[str, Any],
    *,
    market_cap: float | None = None,
    ref_price: float | None = None,
) -> XbrlFundamentals:
    """Recompute price-dependent ratios (derived market cap, EV, Altman Z) on cached XBRL fundamentals."""
    valid_fields = set(XbrlFundamentals.__dataclass_fields__.keys())
    clean = {k: v for k, v in raw.items() if k in valid_fields}
    f = XbrlFundamentals(**clean)
    derived_mcap = (
        round(f.shares_outstanding * ref_price, 2)
        if f.shares_outstanding is not None and ref_price is not None and ref_price > 0
        else None
    )
    effective_mcap = market_cap if market_cap is not None else derived_mcap
    f.derived_market_cap = derived_mcap
    f.derived_enterprise_value = (
        round(effective_mcap + (f.net_debt or 0.0), 2) if effective_mcap is not None else None
    )
    if (
        f.total_assets not in (None, 0)
        and f.total_liabilities not in (None, 0)
        and f.current_assets is not None
        and f.current_liabilities is not None
        and f.retained_earnings is not None
        and f.ebit is not None
        and f.ttm_revenue is not None
        and effective_mcap is not None
    ):
        wc = f.current_assets - f.current_liabilities
        f.altman_z = (
            1.2 * (wc / f.total_assets)
            + 1.4 * (f.retained_earnings / f.total_assets)
            + 3.3 * (f.ebit / f.total_assets)
            + 0.6 * (effective_mcap / f.total_liabilities)
            + 1.0 * (f.ttm_revenue / f.total_assets)
        )
    else:
        f.altman_z = None
    return f


def latest_reported_calendar_quarter(as_of: dt.date, filing_lag_days: int = 50) -> tuple[int, int]:
    """(year, quarter) of the newest calendar quarter that ended at least `filing_lag_days` ago (10-Qs are due 40-45
    days after quarter end), so most filers have reported it."""
    d = as_of - dt.timedelta(days=filing_lag_days)
    q = (d.month - 1) // 3 + 1
    q_end_month = q * 3
    q_end = dt.date(d.year, q_end_month, 31 if q_end_month in (3, 12) else 30)
    if q_end > d:
        q -= 1
        if q == 0:
            return d.year - 1, 4
    return d.year, q
