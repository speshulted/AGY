"""Lazy Prices 10-Q / 10-K text-diff scoring (Cohen, Malloy & Nguyen, 2020).

Compares a company's newest 10-Q or 10-K Risk Factors / MD&A text against its prior-year
comparable filing. Large quiet wording shifts and newly added distress/uncertainty language
historically predict negative forward alpha, especially in under-covered small-cap stocks.

Purely deterministic (zero ML dependencies); all network reads go through `SecEdgarClient`.
"""

from __future__ import annotations

import datetime as dt
import html
import math
import re
from collections import Counter
from typing import Any

_STOPWORDS = frozenset({
    "the", "and", "for", "that", "with", "from", "this", "are", "was", "were", "have", "has",
    "had", "not", "but", "our", "their", "its", "which", "may", "can", "will", "would", "could",
    "should", "such", "other", "into", "more", "than", "any", "all", "been", "being", "also",
    "about", "under", "over", "between", "during", "through", "including", "ended", "months",
    "three", "nine", "six", "fiscal", "year", "years", "quarter", "period", "periods", "company",
    "table", "contents", "item", "part", "form", "million", "thousand", "dollars", "percent",
})

_RISK_TERMS = (
    "going concern",
    "substantial doubt",
    "material weakness",
    "covenant",
    "default",
    "impairment",
    "restructuring",
    "delisting",
    "subpoena",
    "investigation",
    "litigation",
    "bankruptcy",
    "liquidity",
    "dilution",
    "shortfall",
    "attrition",
    "layoff",
    "tariff",
    "disruption",
    "cybersecurity",
    "restatement",
)

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|ix:header|xbrli:context)[^>]*>.*?</(?:script|style|ix:header|xbrli:context)>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"[a-z]{3,}")
_MAX_SECTION_CHARS = 65_000


def clean_filing_html(raw_html: str) -> str:
    """Strip HTML/XBRL markup and normalize whitespace from an SEC filing document."""
    if not raw_html:
        return ""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_risk_and_mda(text: str, max_chars: int = _MAX_SECTION_CHARS) -> str:
    """Extract Risk Factors (Item 1A) and MD&A (Item 2 / Item 7) slices when detectable, else body slice."""
    if not text:
        return ""
    low = text.lower()
    slices: list[str] = []
    # Match narrative headings rather than the Table of Contents (skip earliest TOC hit if a later hit exists)
    for pat in (
        r"item\s+1a\.?\s+risk\s+factors",
        r"item\s+(?:7|2)\.?\s+management(?:'s|\u2019s)?\s+discussion\s+and\s+analysis",
    ):
        matches = list(re.finditer(pat, low))
        if not matches:
            continue
        start = matches[-1].start() if len(matches) >= 2 else matches[0].start()
        slices.append(text[start : start + max_chars // 2])
    if slices:
        return " ".join(slices)[:max_chars]
    return text[:max_chars]


def _tokenize(text: str) -> Counter[str]:
    words = [w for w in _TOKEN_RE.findall(text.lower()) if w not in _STOPWORDS]
    return Counter(words)


def _cosine_similarity(c1: Counter[str], c2: Counter[str]) -> float:
    if not c1 or not c2:
        return 0.0
    common = set(c1) & set(c2)
    dot = sum(c1[k] * c2[k] for k in common)
    norm1 = math.sqrt(sum(v * v for v in c1.values()))
    norm2 = math.sqrt(sum(v * v for v in c2.values()))
    if norm1 <= 0 or norm2 <= 0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm1 * norm2)))


def _jaccard_similarity(c1: Counter[str], c2: Counter[str]) -> float:
    s1, s2 = set(c1), set(c2)
    union = s1 | s2
    if not union:
        return 0.0
    return len(s1 & s2) / len(union)


def _risk_term_counts(text: str) -> dict[str, int]:
    low = text.lower()
    return {term: low.count(term) for term in _RISK_TERMS}


def compute_lazy_prices_score(
    current_text: str,
    prior_text: str,
    current_meta: dict[str, Any] | None = None,
    prior_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute Lazy Prices similarity, change ratio, and newly added distress terms between two filings."""
    cur_body = extract_risk_and_mda(clean_filing_html(current_text))
    pri_body = extract_risk_and_mda(clean_filing_html(prior_text))
    c_tok = _tokenize(cur_body)
    p_tok = _tokenize(pri_body)
    if sum(c_tok.values()) < 30 or len(c_tok) < 10 or sum(p_tok.values()) < 30 or len(p_tok) < 10:
        return {"available": False, "reason": "insufficient comparable text in filings"}

    cos = _cosine_similarity(c_tok, p_tok)
    jac = _jaccard_similarity(c_tok, p_tok)
    change_score = round(1.0 - cos, 4)
    cur_len = sum(c_tok.values())
    pri_len = max(sum(p_tok.values()), 1)
    len_change_pct = round((cur_len - pri_len) / pri_len * 100.0, 1)

    cur_risks = _risk_term_counts(cur_body)
    pri_risks = _risk_term_counts(pri_body)
    added_terms: list[str] = []
    net_risk_additions = 0
    for term in _RISK_TERMS:
        delta = cur_risks[term] - pri_risks[term]
        if delta > 0:
            net_risk_additions += delta
            added_terms.append(f"{term} (+{delta})")

    if change_score >= 0.25 or (change_score >= 0.18 and len(added_terms) >= 3):
        signal = "HIGH_CHANGE"
    elif change_score >= 0.12 or len(added_terms) >= 3:
        signal = "MODERATE_CHANGE"
    else:
        signal = "LOW_CHANGE"

    cm = current_meta or {}
    pm = prior_meta or {}
    form_type = str(cm.get("form") or pm.get("form") or "10-Q/10-K")
    cur_date = cm.get("filing_date")
    pri_date = pm.get("filing_date")
    risk_note = f", added risk terms: {', '.join(added_terms[:4])}" if added_terms else ""
    summary = (
        f"{form_type} YoY text change {change_score * 100:.1f}% ({signal.replace('_', ' ')}, "
        f"cosine {cos:.2f}, length {len_change_pct:+.1f}%{risk_note})"
    )

    return {
        "available": True,
        "form_type": form_type,
        "current_filing_date": cur_date,
        "prior_filing_date": pri_date,
        "cosine_similarity": round(cos, 4),
        "jaccard_similarity": round(jac, 4),
        "change_score": change_score,
        "length_change_pct": len_change_pct,
        "new_risk_terms_count": len(added_terms),
        "net_risk_mentions_added": net_risk_additions,
        "risk_terms_added": added_terms[:8],
        "signal": signal,
        "summary": summary,
        "current_url": cm.get("url"),
        "prior_url": pm.get("url"),
    }


def find_comparable_filings(cik: int, submissions: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Locate the newest 10-Q or 10-K and its prior-year comparable filing (300-440 days earlier)."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []

    rows: list[dict[str, Any]] = []
    for idx, form in enumerate(forms):
        f = str(form).upper().strip()
        if f not in {"10-Q", "10-K"}:
            continue
        fdate_s = dates[idx] if idx < len(dates) else ""
        acc = accessions[idx] if idx < len(accessions) else ""
        pdoc = docs[idx] if idx < len(docs) else ""
        if not fdate_s or not acc or not pdoc:
            continue
        try:
            fdate = dt.date.fromisoformat(fdate_s[:10])
        except ValueError:
            continue
        acc_nodash = acc.replace("-", "")
        rows.append(
            {
                "form": f,
                "filing_date": fdate.isoformat(),
                "date_obj": fdate,
                "accession": acc,
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{pdoc}",
            }
        )

    if len(rows) < 2:
        return None
    newest = rows[0]
    for cand in rows[1:]:
        if cand["form"] != newest["form"]:
            continue
        delta_days = (newest["date_obj"] - cand["date_obj"]).days
        if 300 <= delta_days <= 440:
            return newest, cand
    return None


def fetch_lazy_prices_for_ticker(
    sec_client: Any,
    ticker: str,
    cik: int | None = None,
    research_cache: Any = None,
) -> dict[str, Any]:
    """Fetch the newest 10-Q/10-K and prior-year comparable filing from SEC EDGAR and score text shift."""
    try:
        resolved_cik = cik
        if resolved_cik is None:
            resolved_cik = sec_client.get_ticker_cik_map().get(ticker.upper())
        if resolved_cik is None:
            return {"available": False, "reason": "no SEC CIK for ticker"}
        submissions = sec_client.fetch_submissions(int(resolved_cik))
        pair = find_comparable_filings(int(resolved_cik), submissions)
        if pair is None:
            return {"available": False, "reason": "no prior-year comparable 10-Q/10-K found"}
        cur_meta, pri_meta = pair
        if research_cache is not None:
            cached = research_cache.get_lazy_prices(
                int(resolved_cik),
                str(cur_meta.get("accession") or ""),
                str(pri_meta.get("accession") or ""),
            )
            if cached is not None:
                return cached
        cur_resp = sec_client._get(cur_meta["url"])
        pri_resp = sec_client._get(pri_meta["url"])
        result = compute_lazy_prices_score(
            cur_resp.text[:350_000],
            pri_resp.text[:350_000],
            current_meta=cur_meta,
            prior_meta=pri_meta,
        )
        if research_cache is not None and result.get("available"):
            research_cache.put_lazy_prices(
                int(resolved_cik),
                str(cur_meta.get("accession") or ""),
                str(pri_meta.get("accession") or ""),
                result,
            )
        return result
    except Exception as exc:
        return {"available": False, "reason": f"Lazy Prices fetch unavailable ({type(exc).__name__})"}
