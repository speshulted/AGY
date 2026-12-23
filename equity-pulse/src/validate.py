"""Deterministic Stage 3 Fact Validator for reports/YYYY-MM-DD.md."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.config import UniverseConfig, load_universe_config
from src.ledger.store import signal_context

# Matches structured ticker card headers like: ### [LONG] NVDA — Bucket 1 (1-5d) or Bucket 4 (2-8w)
CARD_HEADER_RE = re.compile(
    r"^###\s+\[(LONG|SHORT)\]\s+([A-Z0-9.\-]+)\s+[—\-]+\s+Bucket\s+([1234])",
    re.MULTILINE,
)

PRICE_LINE_RE = {
    "ref_price": re.compile(r"Ref(?:erence)?\s+Price\*{0,2}:\*{0,2}\s*\$?([0-9][0-9,]*\.?[0-9]*)", re.IGNORECASE),
    "entry_low": re.compile(r"Entry(?:\s+Zone)?\*{0,2}:\*{0,2}\s*\$?([0-9][0-9,]*\.?[0-9]*)", re.IGNORECASE),
    "entry_high": re.compile(r"Entry(?:\s+Zone)?\*{0,2}:\*{0,2}\s*\$?[0-9][0-9,]*\.?[0-9]*\s*[\-–to]+\s*\$?([0-9][0-9,]*\.?[0-9]*)", re.IGNORECASE),
    "stop_price": re.compile(r"Stop(?:\s+Price)?\*{0,2}:\*{0,2}\s*\$?([0-9][0-9,]*\.?[0-9]*)", re.IGNORECASE),
    "target_price": re.compile(r"Target(?:\s+Price)?\*{0,2}:\*{0,2}\s*\$?([0-9][0-9,]*\.?[0-9]*)", re.IGNORECASE),
    "rvol_20d": re.compile(r"RVOL(?:_20d)?\*{0,2}:\*{0,2}\s*([0-9]+\.?[0-9]*)x?", re.IGNORECASE),
}


# Analyst conviction, one line per card: `- **Conviction**: 4/5 — <one-sentence reason>` (the "/5" is optional).
# A missing line or a value outside 1-5 records NULL; it never fails the card.
CONVICTION_RE = re.compile(
    r"^\s*[-*]\s*\*{0,2}Conviction\*{0,2}:\*{0,2}\s*([0-9]+)(?:\s*(?:/|of|out of)\s*5)?\s*[.)]?\s*(?:[—–\-:;,]+\s*)?(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
NOT_REVIEWED_RE = re.compile(r"^[ \t]*[-*][ \t]*\*\*Review\*\*:[ \t]*Not reviewed", re.MULTILINE | re.IGNORECASE)
# The card's write-up of the catalyst (Buckets 1-2) or the forensic thesis (Bucket 3), stored as catalyst_summary.
CATALYST_MAX_CHARS = 2000


def parse_conviction(block: str) -> tuple[int | None, str | None]:
    """(conviction 1-5, reason) from a card; (None, None) when absent or out of range."""
    m = CONVICTION_RE.search(block)
    if not m:
        return None, None
    level = int(m.group(1))
    if not 1 <= level <= 5:
        return None, None
    reason = m.group(2).strip().strip("*").strip() or None
    return level, reason


@dataclass
class ValidationResult:
    ok: bool
    cards_checked: int = 0
    errors: list[str] = field(default_factory=list)
    parsed_signals: list[dict[str, Any]] = field(default_factory=list)
    # Per card, in report order: (card index, ticker, direction, bucket, that card's errors). Lets the driver drop
    # only a failing card instead of failing the whole brief.
    card_errors: list[tuple[int, str, str, int, list[str]]] = field(default_factory=list)


def _to_float(match: re.Match[str] | None) -> float | None:
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


LEVEL_TOLERANCE_USD = 0.005  # entry/stop/target must match the screen to the cent (half a cent absorbs float noise)


def _within_tolerance(reported: float, truth: float, tol_pct: float) -> bool:
    if truth == 0:
        return abs(reported) <= 1e-6
    return abs(reported - truth) / abs(truth) <= tol_pct


def validate_report_text(
    report_text: str,
    candidates_payload: dict[str, Any],
    cfg: UniverseConfig | None = None,
) -> ValidationResult:
    """Validate ticker cards in a daily report against candidates JSON & standing invariants."""
    config = cfg or load_universe_config()
    errors: list[str] = []
    parsed_signals: list[dict[str, Any]] = []

    # Build lookup of candidate truth by (ticker, direction, bucket) and by ticker
    cand_by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
    cand_by_ticker: dict[str, dict[str, Any]] = {}
    for bucket_key in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
        for item in candidates_payload.get("buckets", {}).get(bucket_key, []):
            t = str(item["ticker"]).upper()
            d = str(item["direction"]).upper()
            b = int(item["bucket"])
            cand_by_key[(t, d, b)] = item
            cand_by_ticker[t] = item

    # Hard check: no blocked ticker mentioned as a recommended card anywhere in the report
    matches = list(CARD_HEADER_RE.finditer(report_text))
    card_errors: list[tuple[int, str, str, int, list[str]]] = []
    # A card ends at the next card or the next `## ` section, so a section after the last card (the rejected list,
    # the open-picks check) is never read as part of that card.
    for i, (start, end, m) in enumerate(_card_spans(report_text)):
        direction = m.group(1).upper()
        ticker = m.group(2).upper()
        bucket = int(m.group(3))
        block = report_text[start:end]
        before = len(errors)
        _check_card(block, ticker, direction, bucket, config, cand_by_key, cand_by_ticker, candidates_payload,
                    errors, parsed_signals)
        if len(errors) > before:
            card_errors.append((i, ticker, direction, bucket, errors[before:]))

    return ValidationResult(
        ok=len(errors) == 0,
        cards_checked=len(matches),
        errors=errors,
        parsed_signals=parsed_signals,
        card_errors=card_errors,
    )


def _check_card(block: str, ticker: str, direction: str, bucket: int, config: UniverseConfig,
                cand_by_key: dict[tuple[str, str, int], dict[str, Any]], cand_by_ticker: dict[str, dict[str, Any]],
                candidates_payload: dict[str, Any], errors: list[str], parsed_signals: list[dict[str, Any]]) -> None:
    """One card's checks; appends its errors and, when it passes the level checks, its parsed signal."""
    if ticker in config.do_not_trade:
        errors.append(f"{ticker}: present in do_not_trade blocklist.")
        return
    # Only the exact (ticker, side, bucket) the screen produced: a card under another bucket or side would be
    # recorded with that bucket's horizon, cooldown and scorecard group, on levels the screen made for a different trade.
    truth = cand_by_key.get((ticker, direction, bucket))
    if truth is None:
        other = cand_by_ticker.get(ticker)
        why = (f"the screen has it as {str(other['direction']).lower()}, Bucket {int(other['bucket'])}" if other
               else "not found in candidates JSON")
        errors.append(f"{ticker} ({direction}, Bucket {bucket}): not a screen candidate on this side and bucket ({why}).")
        return
    if block:  # the rest keeps the indentation it had inside the old per-card loop

        # Read only the two level lines, never prose: "analysts' price target: $20" in a Takeaway is not the Target.
        levels = level_lines(block)
        ref_p = _to_float(PRICE_LINE_RE["ref_price"].search(levels))
        entry_lo = _to_float(PRICE_LINE_RE["entry_low"].search(levels))
        entry_hi = _to_float(PRICE_LINE_RE["entry_high"].search(levels)) or entry_lo
        stop_p = _to_float(PRICE_LINE_RE["stop_price"].search(levels))
        target_p = _to_float(PRICE_LINE_RE["target_price"].search(levels))
        rvol_p = _to_float(PRICE_LINE_RE["rvol_20d"].search(levels))

        # 1. Verify numeric facts match candidates JSON
        if ref_p is None:
            errors.append(f"{ticker}: missing 'Ref Price'.")
        elif not _within_tolerance(ref_p, float(truth["ref_price"]), config.numeric_tolerance_pct):
            errors.append(
                f"{ticker}: Ref Price ${ref_p:.2f} deviates from candidates JSON ${float(truth['ref_price']):.2f}."
            )

        if rvol_p is not None and truth.get("rvol_20d") is not None:
            if not _within_tolerance(rvol_p, float(truth["rvol_20d"]), max(config.numeric_tolerance_pct, 0.05)):
                errors.append(
                    f"{ticker}: RVOL {rvol_p:.2f}x deviates from candidates JSON {float(truth['rvol_20d']):.2f}x."
                )

        # 1b. The levels the ledger grades on must be the screen's, not model-written: entry zone, stop, target
        # agree to the cent (the screen already rounds to cents), and the screen's own values are what get recorded.
        for label, val, key in (("Entry low", entry_lo, "entry_low"), ("Entry high", entry_hi, "entry_high"),
                                ("Stop Price", stop_p, "stop_price"), ("Target Price", target_p, "target_price")):
            if val is not None and truth.get(key) is not None:
                if abs(val - float(truth[key])) > LEVEL_TOLERANCE_USD:
                    errors.append(f"{ticker}: {label} ${val:.2f} deviates from candidates JSON ${float(truth[key]):.2f}.")
        # A card must print its own levels (step 2 flags a missing one); the screen's values only replace levels
        # the card actually shows.
        card_has_levels = None not in (entry_lo, entry_hi, stop_p, target_p)
        if card_has_levels and truth.get("entry_low") is not None and truth.get("stop_price") is not None:
            entry_lo = float(truth["entry_low"])
            entry_hi = float(truth.get("entry_high") or truth["entry_low"])
            stop_p, target_p = float(truth["stop_price"]), float(truth["target_price"])

        # 2. Verify stop/target orientation and R:R >= min_reward_risk_ratio (2.0)
        if entry_lo is None or entry_hi is None or stop_p is None or target_p is None:
            errors.append(f"{ticker}: missing Entry / Stop / Target price levels.")
        else:
            entry_mid = (entry_lo + entry_hi) / 2.0
            if direction == "LONG":
                risk = entry_mid - stop_p
                reward = target_p - entry_mid
            else:
                risk = stop_p - entry_mid
                reward = entry_mid - target_p

            if risk <= 0 or reward <= 0:
                errors.append(f"{ticker} ({direction}): invalid stop (${stop_p}) / target (${target_p}) vs entry (${entry_mid:.2f}).")
            else:
                rr = reward / risk
                if rr + 1e-6 < config.min_reward_risk_ratio:
                    errors.append(
                        f"{ticker} ({direction}): R:R {rr:.2f} violates minimum {config.min_reward_risk_ratio:.1f}."
                    )
                else:
                    # Why the pick was made (screen fields), plus the analyst's conviction and catalyst write-up
                    context = signal_context(truth, candidates_payload)
                    conviction, conviction_reason = parse_conviction(block)
                    # The whole bullet, with its indented sub-lines (a real analyst writes it as sub-bullets)
                    cat = re.search(r"^[ \t]*[-*][ \t]*\*\*(?:Catalyst Check|Forensic Thesis)\*\*:[ \t]*(.*(?:\n[ \t]+\S.*)*)",
                                    block, re.MULTILINE)
                    if cat and cat.group(1).strip():
                        summary = " ".join(ln.strip() for ln in cat.group(1).splitlines() if ln.strip())
                        context["catalyst_summary"] = summary[:CATALYST_MAX_CHARS]
                    parsed_signals.append(
                        {
                            "ticker": ticker,
                            "direction": direction,
                            "bucket": bucket,
                            "market_cap": truth.get("market_cap"),
                            "ref_price": float(truth["ref_price"]),  # the screen's, never a cents-rounded copy
                            "entry_low": entry_lo,
                            "entry_high": entry_hi,
                            "stop_price": stop_p,
                            "target_price": target_p,
                            "reward_risk_ratio": round(rr, 2),
                            "sec_urls": truth.get("sec_urls", []),
                            "ref_date": (truth.get("metrics") or {}).get("as_of"),
                            "critic_warnings": "; ".join(truth.get("warnings", [])),
                            "conviction": conviction,
                            "conviction_reason": conviction_reason,
                            "horizon_days": truth.get("horizon_days"),
                            # 0 when the card is the analyst's own, published without the critic's review
                            "critic_reviewed": 0 if NOT_REVIEWED_RE.search(block) else 1,
                            **context,
                        }
                    )

        # 3. Verify mandatory counter-thesis section
        if direction == "LONG":
            if not re.search(r"how this fails|invalidation", block, re.IGNORECASE):
                errors.append(f"{ticker} (LONG): missing mandatory 'How this fails (Invalidation)' counter-thesis.")
        else:
            if not re.search(r"squeeze|upside hazard", block, re.IGNORECASE):
                errors.append(f"{ticker} (SHORT): missing mandatory 'Squeeze / Upside Hazard' counter-thesis.")


# ---- code-written lines, figure check and per-card repair (review items 3, 8, 16, 21) ---------------------------

NO_SETUPS_LINE = "No setups passed review today."
REJECTED_HEADING = "## Rejected / Filtered Candidates"
_FIXED_LINE_RE = re.compile(
    r"^[ \t]*[-*][ \t]*\*\*(?:Ref(?:erence)?\s+Price|Entry(?:\s+Zone)?|Stop(?:\s+Price)?|Target(?:\s+Price)?)\*\*.*\n?",
    re.MULTILINE | re.IGNORECASE,
)
_TAKEAWAY_RE = re.compile(r"^[ \t]*[-*][ \t]*\*\*Plain-English Takeaway\*\*.*\n?", re.MULTILINE)
_TRADE_BLUEPRINT_RE = re.compile(
    r"^[ \t]*[-*][ \t]*\*\*How to Lay This Trade\b[^\n]*\n(?:[ \t]+[-*][^\n]*\n?)*",
    re.MULTILINE | re.IGNORECASE,
)
_BLUEPRINT_ANCHOR_RE = re.compile(
    r"^[ \t]*[-*][ \t]*\*\*(?:Risk Flags|How this fails|Squeeze / Upside Hazard)\b",
    re.MULTILINE | re.IGNORECASE,
)
_BULLET_RE = r"^[ \t]*[-*][ \t]*\*\*{label}\*\*:[ \t]*(.*(?:\n[ \t]+\S.*)*)"
# Figures the code checks against the JSON: the bullets that must come from the screen data alone. Filing and
# news figures live in Catalyst Check / Forensic Thesis / Evidence, each with its source, and are not checked here.
CHECKED_BULLETS = ("Plain-English Takeaway", "Deterministic Drivers", "Options Flow & Chain")
_LEVEL_LINE_RE = re.compile(
    r"^[ \t]*[-*][ \t]*\*\*(?:Ref(?:erence)?\s+Price|Entry(?:\s+Zone)?|Stop(?:\s+Price)?|Target(?:\s+Price)?)\*\*.*$",
    re.MULTILINE | re.IGNORECASE,
)


def level_lines(block: str) -> str:
    """Only a card's level lines (`- **Ref Price**: ...`, `- **Entry Zone**: ...`, and a separate Stop / Target
    line in older cards): the text the level regexes may read."""
    return "\n".join(m.group(0) for m in _LEVEL_LINE_RE.finditer(block))
_FIGURE_RE = re.compile(
    r"(?<![\w.])(?P<sign>[-+−])?(?P<dollar>\$)?(?P<num>\d{1,3}(?:,\d{3})+|\d+)(?P<dec>\.\d+)?"
    r"(?:\s*(?P<unit>%|percent\b|x\b|times\b|million\b|billion\b|thousand\b|[MBK]\b))?",
    re.IGNORECASE,
)
_SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "billion": 1e9, "b": 1e9}


def fixed_lines(truth: dict[str, Any]) -> str | None:
    """The two lines a program reads, written by code from the screen JSON (item 3); None when the JSON lacks levels."""
    try:
        ref = float(truth["ref_price"])
        lo = float(truth["entry_low"])
        hi = float(truth.get("entry_high") or truth["entry_low"])
        stop, tgt = float(truth["stop_price"]), float(truth["target_price"])
    except (KeyError, TypeError, ValueError):
        return None
    rv = truth.get("rvol_20d")
    rv_s = f"{float(rv):.2f}x" if rv is not None else "not available"
    mc = truth.get("market_cap")
    mc_s = f"${float(mc):,.0f}" if mc is not None else "not available"
    mid = (lo + hi) / 2.0
    risk, reward = (mid - stop, tgt - mid) if str(truth.get("direction", "LONG")).upper() == "LONG" else (stop - mid, mid - tgt)
    rr = truth.get("reward_risk_ratio")
    rr_v = float(rr) if rr is not None else (reward / risk if risk > 0 else 0.0)
    return (f"- **Ref Price**: ${ref:.2f} | **RVOL**: {rv_s} | **Market Cap**: {mc_s}\n"
            f"- **Entry Zone**: ${lo:.2f} - ${hi:.2f} | **Stop Price**: ${stop:.2f} | **Target Price**: ${tgt:.2f} "
            f"(R:R {rr_v:.2f})\n")


def trade_blueprint_lines(truth: dict[str, Any]) -> str | None:
    """Deterministically render `How to Lay This Trade` from `options_playbook` in the screen JSON."""
    pb = truth.get("options_playbook") or {}
    steps = pb.get("steps") if isinstance(pb, dict) else None
    if not steps:
        return None
    direction = str(truth.get("direction", "LONG")).upper()
    if pb.get("available", True):
        side_word = "Call" if direction == "LONG" else "Put"
        title = f"How to Lay This Trade ({side_word} Options — Research Blueprint)"
    else:
        title = "How to Lay This Trade (Stock Shares)"
    vehicle = str(pb.get("recommended_vehicle") or "").strip()
    lines = [f"- **{title}**: {vehicle}" if vehicle else f"- **{title}**:"]
    for step in steps:
        lines.append(f"  - {step}")
    return "\n".join(lines) + "\n"


# Kinds of figure (findings 5 and its re-audit, Sol 2026-12-03): a written figure is confirmed only by a JSON value of
# the same unit. Each JSON field has exactly one kind, from its key path (first rule that matches wins); a figure
# inside a JSON string takes its own unit's kind. A field no rule names confirms nothing.
_FIELD_KINDS: tuple[tuple[re.Pattern[str], str], ...] = (
    # fractions (0.2281 = 22.81%), by field identity: the ingest code stores these as fractions
    (re.compile(r"(?:^|\.)(?:gap_pct|avg_atm_spread_pct|atm_iv|iv|accrual_ratio|short_vol_ratio_\w+|"
                r"latest_short_vol_ratio|earnings_reaction_(?:return|gap))$|growth|perf|(?:^|[._])ret(?:urn)?(?:_|$)",
                re.I), "fraction"),
    (re.compile(r"pct|percent|yield|margin", re.I), "pct"),  # stored as a percent (change_pct 12.5 = 12.5%)
    (re.compile(r"shares|avg_vol|count|days|quarters|score|bucket|turns|qty", re.I), "count"),
    (re.compile(r"rvol|ratio|extension|multiple|_to_|cover|altman|_z$", re.I), "times"),
    (re.compile(r"price|close|open|high|low|sma|ema|atr14|cap|value|enterprise|_ev\b|revenue|cash|debt|assets|"
                r"liabilities|income|ebit|capex|flow|earnings|dollar|usd|entry|stop|target|iwm_", re.I), "dollar"),
    (re.compile(r"vix", re.I), "level"),
)


def _field_kind(path: str) -> str | None:
    """The one kind of a JSON field: the fraction rule reads the whole path (rel_perf.1m.stock), the rest only the
    field's own name, so a parent such as `earnings.` never makes its children dollars."""
    name = path.rsplit(".", 1)[-1]
    for i, (rx, kind) in enumerate(_FIELD_KINDS):
        if rx.search(path if i == 0 else name):
            return kind
    return None
# A dollar figure whose clause names a field ("worth $1 billion") is checked against that field only.
_DOLLAR_CONTEXT = (
    (re.compile(r"worth|valued|valuation|market\s+(?:cap|value)|capitali[sz]", re.I),
     re.compile(r"market_cap|enterprise", re.I)),
    (re.compile(r"volume|traded|trades|turnover", re.I), re.compile(r"dollar_vol|volume", re.I)),
    (re.compile(r"revenue|sales", re.I), re.compile(r"revenue", re.I)),
    (re.compile(r"\bcash\b|liquid|investments|runway", re.I), re.compile(r"cash|liquid|short_term_inv", re.I)),
    (re.compile(r"\bdebt\b|borrow", re.I), re.compile(r"debt", re.I)),
    (re.compile(r"operations|operating", re.I), re.compile(r"operating", re.I)),
    (re.compile(r"profit|\bloss\b|net income|earnings of", re.I), re.compile(r"net_income|ebit", re.I)),
)


def _unit_kinds(unit: str, dollar: bool, dec: bool) -> set[str]:
    unit = unit.lower()
    if unit in ("%", "percent"):
        return {"pct"}
    if unit in ("x", "times"):
        return {"times"}
    if dollar:
        return {"dollar"}
    if unit in _SCALE:
        return {"dollar", "count"}
    # a plain number ("puts per call 0.80", "VIX 18.2"); "fraction" lets a value quoted verbatim from a fraction field
    # ("gap_pct: 0.143") match it, since this repo's Deterministic Drivers bullet may quote exact JSON values
    return {"dollar", "times", "count", "level", "fraction"}


def _numbers(obj: Any, out: list[tuple[float, set[str], str]], path: str = "") -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        kind = _field_kind(path)
        if kind:
            out.append((float(obj), {kind}, path))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _numbers(v, out, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _numbers(v, out, path)
    elif isinstance(obj, str):  # figures inside the screen's own reason strings ("RVOL20=2.50x", "$171,390,000")
        for m in _FIGURE_RE.finditer(obj):
            unit = m.group("unit") or ""
            v = float((m.group("num") + (m.group("dec") or "")).replace(",", "")) * _SCALE.get(unit.lower(), 1.0)
            if m.group("sign") in ("-", "−"):
                v = -v
            kinds = _unit_kinds(unit, bool(m.group("dollar")), bool(m.group("dec")))
            # a bare number in a string ("1-5d", a date, "SMA50") has no unit: it can only confirm a count
            out.append((v, kinds if (unit or m.group("dollar")) else {"count"}, path))


def known_figures(truth: dict[str, Any], payload: dict[str, Any] | None = None) -> list[tuple[float, set[str], str]]:
    """Every number in the candidate's JSON (and the day's macro block) as (value, kinds, key path), plus the few a
    write-up commonly derives: the day's move and the distance from the moving averages and 52-week range (percent).
    Kinds: "dollar", "pct" (stored as a percent), "fraction" (may be written as a percent, x100), "times", "count"."""
    vals: list[tuple[float, set[str], str]] = []
    _numbers(truth, vals)
    if payload:
        _numbers(payload.get("macro") or {}, vals, "macro")
    m = truth.get("metrics") or {}
    close = m.get("close") or truth.get("ref_price")
    try:
        close = float(close) if close is not None else None
    except (TypeError, ValueError):
        close = None
    if close:
        for key in ("prev_close", "sma20", "ema20", "sma50", "sma200", "high_52w", "low_52w", "high_20d", "low_20d",
                    "high_55d", "low_50d"):
            base = m.get(key)
            if isinstance(base, (int, float)) and not isinstance(base, bool) and base:
                vals.append((close / float(base) - 1.0, {"fraction"}, f"derived.{key}"))
                if key != "prev_close":  # the day's move has one sign; "the 50-day is 4% above" reads the other way
                    vals.append((float(base) / close - 1.0, {"fraction"}, f"derived.{key}"))
    return vals


def _figure_matches(value: float, decimals: int, scale: float, kinds: set[str], signed: bool,
                    known: list[tuple[float, set[str], str]], field: re.Pattern[str] | None = None) -> bool:
    """`value` matches a known value of its kind within half its last digit plus 1%; an explicit sign must agree,
    an unsigned figure is compared by size. `field`: only key paths it matches count (a dollar figure's named field)."""
    half_unit = 0.5 * (10 ** -decimals) * scale
    for v, vkinds, path in known:
        if field is not None and not field.search(path):
            continue
        cands = []
        if "pct" in kinds:
            if "pct" in vkinds:
                cands.append(v)
            if "fraction" in vkinds:
                cands.append(v * 100.0)
        elif kinds & vkinds:
            cands.append(v)
        for cand in cands:
            a, b = (cand, value) if signed else (abs(cand), abs(value))
            if abs(a - b) <= half_unit + 0.01 * abs(a) + 1e-9:
                return True
    return False


def unmatched_figures(block: str, truth: dict[str, Any], payload: dict[str, Any] | None = None) -> list[str]:
    """Figures in the screen-only bullets that match nothing in the JSON (item 21). Only figures with a unit
    ($, %, x / times, million / billion) or a decimal point are checked; bare counts ("50-day", "3 insiders") are not.
    A figure is matched only against values of its own kind (Sol audit finding 5): a percent against stored
    percents and fractions, a dollar figure against dollar fields (only the named one when its clause names one:
    "worth", "volume", "revenue", "cash", "debt"), and an explicit + / - sign must agree. Flag-only."""
    known = known_figures(truth, payload)
    bad: list[str] = []
    for label in CHECKED_BULLETS:
        m = re.search(_BULLET_RE.format(label=re.escape(label)), block, re.MULTILINE)
        if not m:
            continue
        body = m.group(1)
        for f in _FIGURE_RE.finditer(body):
            unit = (f.group("unit") or "").lower()
            if not (f.group("dollar") or unit or f.group("dec")):
                continue
            digits = f.group("num").replace(",", "")
            value = float(digits + (f.group("dec") or ""))
            decimals = len(f.group("dec") or "") - (1 if f.group("dec") else 0)
            scale = _SCALE.get(unit, 1.0)
            kinds = _unit_kinds(unit, bool(f.group("dollar")), bool(f.group("dec")))
            signed = f.group("sign") is not None
            if signed and f.group("sign") in ("-", "−"):
                value = -value
            field = None
            if "dollar" in kinds and (f.group("dollar") or unit in _SCALE):
                # the clause before the figure (back to the last sentence or clause break)
                before = re.split(r"[;:]|\.(?!\d)|,\s", body[:f.start()])[-1]
                hits = [(mm.end(), fld) for rx, fld in _DOLLAR_CONTEXT for mm in rx.finditer(before)]
                if hits:
                    field = max(hits, key=lambda h: h[0])[1]
            if not _figure_matches(value * scale, decimals, scale, kinds, signed, known, field):
                text = f.group(0).strip()
                if text not in bad:
                    bad.append(text)
    return bad


def _card_spans(text: str) -> list[tuple[int, int, re.Match[str]]]:
    """(start, end, header match) per card. A card ends at the next card or the next `## ` section heading."""
    heads = list(CARD_HEADER_RE.finditer(text))
    spans = []
    for i, m in enumerate(heads):
        nxt = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        sec = re.search(r"^##\s", text[m.end():nxt], re.MULTILINE)
        end = m.end() + sec.start() if sec else nxt
        spans.append((m.start(), end, m))
    return spans


def _lookup(payload: dict[str, Any]) -> tuple[dict[tuple[str, str, int], dict[str, Any]], dict[str, dict[str, Any]]]:
    by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
    by_ticker: dict[str, dict[str, Any]] = {}
    for bucket_key in ("bucket_1", "bucket_2", "bucket_3", "bucket_4"):
        for item in (payload.get("buckets") or {}).get(bucket_key, []) or []:
            t, d, b = str(item["ticker"]).upper(), str(item["direction"]).upper(), int(item["bucket"])
            by_key[(t, d, b)] = item
            by_ticker[t] = item
    return by_key, by_ticker


def _sanitize_section(text: str) -> str:
    """Model-written section text may not contain card headers (they would be parsed as picks)."""
    return re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)


def insert_section(report: str, heading: str, body: str) -> str:
    """Put a `## heading` section before the first recommendations heading or card (never after the last card, where
    it would read as part of that card); append it when the report has neither."""
    section = f"{heading}\n{_sanitize_section(body).strip()}\n\n"
    anchors = [m.start() for m in (re.search(r"^## Investing Recommendations", report, re.MULTILINE),
                                   re.search(r"^## Short Recommendations", report, re.MULTILINE),
                                   CARD_HEADER_RE.search(report)) if m]
    if not anchors:
        return report.rstrip() + "\n\n" + section
    at = min(anchors)
    return report[:at] + section + report[at:]


def _add_rejected(report: str, lines: list[str]) -> str:
    if not lines:
        return report
    m = re.search(rf"^{re.escape(REJECTED_HEADING)}[ \t]*\n", report, re.MULTILINE)
    add = "".join(f"- {ln}\n" for ln in lines)
    if m:
        return report[:m.end()] + add + report[m.end():]
    return insert_section(report, REJECTED_HEADING, add)


def repair_report(report: str, payload: dict[str, Any], cfg: UniverseConfig | None = None) -> tuple[str, dict[str, Any]]:
    """The code's pass over the critic's brief, before the validator (items 3, 21):
    1. the Ref / Entry / Stop / Target lines of every card are rewritten from the screen JSON;
    2. figures in the screen-only bullets that match nothing in the JSON get a visible Number Check bullet;
    3. a card that still fails a check is cut, and the reason is listed under Rejected / Filtered Candidates.
    Returns (report, notes) with notes = {"dropped": [...], "flagged": {ticker: [figures]}}."""
    config = cfg or load_universe_config()
    by_key, _ = _lookup(payload)
    notes: dict[str, Any] = {"dropped": [], "flagged": {}}
    out, pos = [], 0
    for start, end, m in _card_spans(report):
        d, t, b = m.group(1).upper(), m.group(2).upper(), int(m.group(3))
        block = report[start:end]
        truth = by_key.get((t, d, b))  # exact match only; a card the screen did not produce is cut by the validator
        if truth is not None:
            lines = fixed_lines(dict(truth, direction=d))
            if lines:
                block = _FIXED_LINE_RE.sub("", block)
                tk = _TAKEAWAY_RE.search(block)
                at = tk.end() if tk else block.find("\n") + 1 if "\n" in block else len(block)
                if at == len(block) and not block.endswith("\n"):
                    block += "\n"
                    at = len(block)
                block = block[:at] + lines + block[at:]
            bp = trade_blueprint_lines(dict(truth, direction=d))
            if bp:
                block = _TRADE_BLUEPRINT_RE.sub("", block)
                anchor = _BLUEPRINT_ANCHOR_RE.search(block)
                if anchor:
                    block = block[:anchor.start()] + bp + block[anchor.start():]
                else:
                    if not block.endswith("\n"):
                        block += "\n"
                    block = block + bp
            bad = unmatched_figures(block, truth, payload)
            if bad:
                notes["flagged"][t] = bad
                flag = ("- **Number Check**: The page could not match these figures to the screen's data: "
                        + ", ".join(bad) + ". Read them with care.\n")
                dm = re.search(_BULLET_RE.format(label="Deterministic Drivers"), block, re.MULTILINE)
                at = dm.end() + 1 if dm else len(block.rstrip("\n")) + 1
                block = block[:at] + flag + block[at:] if at <= len(block) else block + flag
        out.append(report[pos:start])
        out.append(block)
        pos = end
    out.append(report[pos:])
    report = "".join(out)

    res = validate_report_text(report, payload, cfg=config)
    if res.card_errors:
        drop = {i for i, *_ in res.card_errors}
        spans = _card_spans(report)
        kept, pos = [], 0
        for i, (start, end, _) in enumerate(spans):
            if i in drop:
                kept.append(report[pos:start])
                pos = end
        kept.append(report[pos:])
        report = "".join(kept)
        lines = []
        for _, t, d, b, errs in res.card_errors:
            notes["dropped"].append({"ticker": t, "direction": d, "bucket": b, "errors": errs})
            lines.append(f"{t} ({'long' if d == 'LONG' else 'short'}, Bucket {b}): cut by the page's own checks "
                         f"after review ({'; '.join(errs)})")
        report = _add_rejected(report, lines)
        if not CARD_HEADER_RE.search(report) and NO_SETUPS_LINE not in report:
            report = report.rstrip() + "\n\n" + NO_SETUPS_LINE + "\n"
    return report, notes


def validate_report(
    report_path: Path,
    candidates_path: Path,
    cfg: UniverseConfig | None = None,
) -> ValidationResult:
    """Validate a report Markdown file against a candidates JSON file."""
    report_text = Path(report_path).read_text(encoding="utf-8")
    candidates_payload = json.loads(Path(candidates_path).read_text(encoding="utf-8"))
    return validate_report_text(report_text, candidates_payload, cfg=cfg)
