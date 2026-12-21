"""Hermetic unit tests for all five Tier 1 Equity Pulse upgrades:
1. Form 4 footnote filtering (10b5-1 & tax-withholding / sell-to-cover separation)
2. Lazy Prices 10-Q / 10-K YoY text-diff scoring
3. FINRA weekly ATS dark-pool footprint & Buckets 1-2 signals
4. Portfolio Correlation & 1%-Risk Sizing Guard (CLI + HTML dashboard)
5. Stage 2.5 Bull/Bear Debate spec & daily_scan.py integration
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from src.cli import main as cli_main
from src.config import load_universe_config
from src.enrich import enrich_candidates
from src.ingest.finra_ats import parse_finra_ats_rows, summarize_ats_footprint
from src.ingest.lazy_prices import compute_lazy_prices_score, find_comparable_filings
from src.ingest.sec_edgar import parse_form4_xml
from src.portfolio_guard import evaluate_candidate_guard
from src.render_html import write_report_dashboard
from src.screener.bucket_breakouts import score_bucket_1
from src.screener.bucket_fundamentals import score_bucket_3
from src.screener.bucket_swings import score_bucket_2
from src.screener.context import candidate_context

FORM4_MIXED_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Jane Officer</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>0</isDirector>
      <isOfficer>1</isOfficer>
      <officerTitle>CFO</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-12-10</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>1000</value><footnoteId id="F1"/></transactionShares>
        <transactionPricePerShare><value>50.00</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-12-11</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>2000</value><footnoteId id="F2"/></transactionShares>
        <transactionPricePerShare><value>51.00</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-12-12</value></transactionDate>
      <transactionCoding><transactionCode>F</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>500</value></transactionShares>
        <transactionPricePerShare><value>52.00</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-12-13</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>3000</value></transactionShares>
        <transactionPricePerShare><value>53.00</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <footnotes>
    <footnote id="F1">Mandatory sell-to-cover transaction to satisfy tax withholding obligations upon vesting of restricted stock units.</footnote>
    <footnote id="F2">Effected pursuant to a Rule 10b5-1 trading plan adopted on March 1, 2026.</footnote>
  </footnotes>
</ownershipDocument>
"""


def test_form4_separates_discretionary_from_10b5_1_and_tax_cover() -> None:
    txs = parse_form4_xml(FORM4_MIXED_XML, filing_url="https://www.sec.gov/example")
    assert len(txs) == 4
    tax_s, plan_s, code_f, disc_s = txs

    assert tax_s.is_tax_withholding is True and tax_s.is_discretionary is False and tax_s.is_10b5_1 is False
    assert "sell-to-cover" in tax_s.footnote_excerpt.lower()
    assert plan_s.is_10b5_1 is True and plan_s.is_discretionary is False
    assert code_f.is_tax_withholding is True and code_f.is_discretionary is False
    assert disc_s.is_discretionary is True and disc_s.is_10b5_1 is False and disc_s.is_tax_withholding is False

    ctx = candidate_context({"sec": {"form4_transactions": [t.to_dict() for t in txs], "sec_status": "ok"}})
    ins = ctx["sec"]["insider_summary"]
    assert ins["open_market_sales"] == 3
    assert ins["discretionary_sales"] == 1
    assert ins["planned_10b5_1_sales"] == 1
    assert ins["tax_withholding_sales"] == 2


def test_bucket2_short_ignores_tax_cover_and_10b5_1_sales() -> None:
    cfg = load_universe_config()
    base_market = {
        "close": 40.0, "sma50": 45.0, "ema20": 42.0, "atr14": 1.2, "market_cap": 800_000_000,
        "rvol_20d": 1.5, "has_lower_high_under_sma50": True, "low_52w": 25.0, "high_52w": 60.0,
    }
    base_short = {"rising_short_trend": True, "short_vol_ratio_5d": 0.52, "short_vol_ratio_20d": 0.44}

    non_disc = [
        {"insider_name": "CEO", "transaction_code": "S", "is_officer": True, "is_10b5_1": True, "is_tax_withholding": False, "is_discretionary": False},
        {"insider_name": "CFO", "transaction_code": "S", "is_officer": True, "is_10b5_1": False, "is_tax_withholding": True, "is_discretionary": False},
        {"insider_name": "COO", "transaction_code": "S", "is_officer": True, "is_10b5_1": False, "is_tax_withholding": False, "is_discretionary": True},
    ]
    rec_noise = {"ticker": "NOIS", "market": base_market, "sec": {"form4_transactions": non_disc}, "short_interest": base_short, "earnings": {}}
    assert score_bucket_2(rec_noise, cfg) == []

    disc = [
        {"insider_name": n, "transaction_code": "S", "is_officer": True, "is_10b5_1": False, "is_tax_withholding": False, "is_discretionary": True}
        for n in ("CEO", "CFO", "COO")
    ]
    rec_real = {"ticker": "REAL", "market": base_market, "sec": {"form4_transactions": disc}, "short_interest": base_short, "earnings": {}}
    out = score_bucket_2(rec_real, cfg)
    assert len(out) == 1 and out[0]["direction"] == "SHORT"


def test_lazy_prices_scores_stable_vs_high_change_and_feeds_bucket3() -> None:
    stable_text = (
        "<html><body><h2>Item 1A. Risk Factors</h2>"
        + " ".join(["revenue customer demand competition supply chain manufacturing software cloud margin expansion"] * 12)
        + "</body></html>"
    )
    shifted_text = (
        "<html><body><h2>Item 1A. Risk Factors</h2>"
        + " ".join(["going concern substantial doubt covenant default material weakness impairment restructuring delisting subpoena investigation dilution shortfall"] * 10)
        + "</body></html>"
    )

    low = compute_lazy_prices_score(stable_text, stable_text, {"form": "10-Q", "filing_date": "2026-11-10"}, {"form": "10-Q", "filing_date": "2025-11-10"})
    assert low["available"] is True and low["signal"] == "LOW_CHANGE" and low["cosine_similarity"] >= 0.99

    high = compute_lazy_prices_score(shifted_text, stable_text, {"form": "10-Q", "filing_date": "2026-11-10"}, {"form": "10-Q", "filing_date": "2025-11-10"})
    assert high["available"] is True and high["signal"] == "HIGH_CHANGE"
    assert high["change_score"] > 0.5 and high["new_risk_terms_count"] >= 5

    subs = {
        "filings": {
            "recent": {
                "form": ["8-K", "10-Q", "10-Q", "10-K", "10-Q"],
                "filingDate": ["2026-12-01", "2026-11-05", "2026-08-05", "2026-03-01", "2025-11-06"],
                "accessionNumber": ["0-1", "0-2", "0-3", "0-4", "0-5"],
                "primaryDocument": ["a.htm", "q3_26.htm", "q2_26.htm", "k25.htm", "q3_25.htm"],
            }
        }
    }
    pair = find_comparable_filings(1234, subs)
    assert pair is not None and pair[0]["filing_date"] == "2026-11-05" and pair[1]["filing_date"] == "2025-11-06"

    cfg = load_universe_config()
    rec_short = {
        "ticker": "DRFT",
        "market": {"close": 25.0, "market_cap": 500_000_000, "enterprise_value": 550_000_000, "low_52w": 12.0, "high_52w": 45.0, "rvol_20d": 1.3},
        "sec": {
            "fundamentals": {"accrual_ratio": 0.14, "ttm_revenue": 200_000_000},
            "dilution": {"has_active_shelf_90d": False},
            "lazy_prices": high,
        },
    }
    res_short = score_bucket_3(rec_short, cfg)
    assert len(res_short) == 1 and any("Lazy Prices filing shift" in r for r in res_short[0]["reasons"])


def test_enrich_candidates_attaches_lazy_prices_and_skips_etf(tmp_path: Path) -> None:
    p = tmp_path / "candidates_2026-12-18.json"
    p.write_text(
        json.dumps(
            {
                "run_date": "2026-12-18",
                "buckets": {
                    "bucket_3": [{"ticker": "AAA", "direction": "LONG", "bucket": 3, "sec": {"cik": 100}, "warnings": []}],
                    "bucket_4": [{"ticker": "XLK", "direction": "LONG", "bucket": 4, "warnings": []}],
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeFetch:
        def info(self, t):
            return {"longName": t, "sector": "Technology"}

        def closes(self, t, end):
            return []

    called: list[str] = []

    def _lp(sym: str, cik=None):
        called.append(sym)
        return {"available": True, "signal": "HIGH_CHANGE", "summary": "10-Q YoY text change 35.0%"}

    enrich_candidates(p, fetcher=_FakeFetch(), lazy_prices_fetcher=_lp)
    out = json.loads(p.read_text(encoding="utf-8"))
    assert called == ["AAA"]
    aaa = out["buckets"]["bucket_3"][0]
    assert aaa["lazy_prices"]["signal"] == "HIGH_CHANGE"
    assert any("LAZY PRICES FILING SHIFT" in w for w in aaa["warnings"])
    assert "lazy_prices" not in out["buckets"]["bucket_4"][0]


def test_finra_ats_parsing_spike_and_bucket1_scoring() -> None:
    rows = [
        {"issueSymbolIdentifier": "ACME", "weekStartDate": "2026-12-07", "totalWeeklyShareQuantity": 1_800_000, "totalWeeklyTradeCount": 4_000},
        {"issueSymbolIdentifier": "ACME", "weekStartDate": "2026-11-30", "totalWeeklyShareQuantity": 800_000, "totalWeeklyTradeCount": 3_200},
        {"issueSymbolIdentifier": "ACME", "weekStartDate": "2026-11-23", "totalWeeklyShareQuantity": 750_000, "totalWeeklyTradeCount": 3_000},
        {"issueSymbolIdentifier": "ACME", "weekStartDate": "2026-11-16", "totalWeeklyShareQuantity": 850_000, "totalWeeklyTradeCount": 3_400},
    ]
    parsed = parse_finra_ats_rows(rows)
    summary = summarize_ats_footprint(parsed["ACME"], avg_daily_vol_20d=1_500_000)
    assert summary["available"] is True
    assert summary["ats_accumulation_spike"] is True
    assert summary["ats_vol_ratio_4w"] >= 2.0
    assert summary["avg_shares_per_trade"] == 450.0

    cfg = load_universe_config()
    rec = {
        "ticker": "ACME",
        "market": {
            "close": 50.0, "sma50": 45.0, "sma200": 40.0, "high_20d": 49.0, "high_55d": 49.5,
            "atr14": 1.5, "atr_extension": 1.2, "rvol_20d": 2.4, "market_cap": 1_200_000_000, "high_52w": 70.0,
        },
        "sec": {"eight_k_events": [], "dilution": {}},
        "ats_footprint": summary,
    }
    res = score_bucket_1(rec, cfg)
    assert len(res) == 1 and any("FINRA ATS dark-pool accumulation" in r for r in res[0]["reasons"])


def test_portfolio_guard_overlap_sizing_cli_and_html(tmp_path: Path, capsys) -> None:
    portfolio = {
        "summary": {"total_account_value": 100_000.0},
        "core_positions": [
            {"symbol": "NVDA", "live_weight_pct": 14.0, "sector": "Technology", "description": "NVIDIA CORP"},
            {"symbol": "PLTR", "live_weight_pct": 8.0, "sector": "Technology", "description": "PALANTIR TECH"},
        ],
    }

    # Direct already-held Long -> CONCENTRATED
    g_nvda = evaluate_candidate_guard(
        {"ticker": "NVDA", "direction": "LONG", "entry_low": 138.0, "entry_high": 142.0, "stop_price": 126.0, "sector": "Technology"},
        portfolio,
    )
    assert g_nvda["status"] == "CONCENTRATED" and g_nvda["already_held"] is True
    assert g_nvda["suggested_max_weight_pct"] == 10.0  # 1% / 10% stop = 10% cap
    assert g_nvda["risk_budget_usd"] == 1000.0

    # Correlated sector Long pushing Technology over 25% cap -> CONCENTRATED
    g_amd = evaluate_candidate_guard(
        {"ticker": "AMD", "direction": "LONG", "entry_low": 150.0, "entry_high": 150.0, "stop_price": 135.0, "sector": "Technology"},
        portfolio,
    )
    assert g_amd["status"] == "CONCENTRATED"
    assert any("CORRELATED SECTOR CAP" in f for f in g_amd["flags"])

    # Uncorrelated Healthcare Long -> CLEAR
    g_xlv = evaluate_candidate_guard(
        {"ticker": "XLV", "direction": "LONG", "entry_low": 140.0, "entry_high": 140.0, "stop_price": 126.0, "sector": "Healthcare"},
        portfolio,
    )
    assert g_xlv["status"] == "CLEAR" and g_xlv["flags"] == []

    # End-to-end CLI portfolio-guard + HTML dashboard rendering
    cand_path = tmp_path / "candidates_2026-12-18.json"
    port_path = tmp_path / "portfolio_2026-12-18.json"
    rep_path = tmp_path / "2026-12-18.md"
    cand_path.write_text(
        json.dumps(
            {
                "run_date": "2026-12-18",
                "buckets": {
                    "bucket_2": [
                        {
                            "ticker": "AMD", "direction": "LONG", "bucket": 2, "horizon": "2-8w",
                            "ref_price": 150.0, "entry_low": 148.0, "entry_high": 152.0,
                            "stop_price": 135.0, "target_price": 185.0, "sector": "Technology", "score": 84.0,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    port_path.write_text(json.dumps(portfolio), encoding="utf-8")
    rep_path.write_text(
        "# Equity Pulse Daily Research Brief — 2026-12-18\n\n## Investing Recommendations (Long)\n\n"
        "### [LONG] AMD — Bucket 2 (2-8w)\n"
        "- **Plain-English Takeaway**: Breakout in semis.\n"
        "- **Ref Price**: $150.00 | **RVOL**: 2.10x | **Market Cap**: $240,000,000,000\n"
        "- **Entry Zone**: $148.00 - $152.00 | **Stop Price**: $135.00 | **Target Price**: $185.00 (R:R 2.33)\n"
        "- **How this fails (Invalidation)**: Break below $135.00.\n",
        encoding="utf-8",
    )
    assert cli_main(["portfolio-guard", "--candidates", str(cand_path), "--portfolio", str(port_path)]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status_counts"]["CONCENTRATED"] == 1

    html_path, _ = write_report_dashboard(rep_path, cand_path, output_dir=tmp_path, portfolio_path=port_path)
    html_text = html_path.read_text(encoding="utf-8")
    assert "Portfolio Overlap &amp; Risk Budget" in html_text
    assert "CONCENTRATED" in html_text
    assert "blocklist" not in html_text.lower()


def test_stage25_debate_spec_and_workflow_wiring() -> None:
    root = Path(__file__).resolve().parents[1]
    debater = (root / ".agents" / "agents" / "devil-advocate-debater.md").read_text(encoding="utf-8")
    critic = (root / ".agents" / "agents" / "risk-critic.md").read_text(encoding="utf-8")
    wf = (root / "workflows" / "daily_scan.py").read_text(encoding="utf-8")

    assert "Bear Prosecutor" in debater and "Bull Defender" in debater and "STRONG_OBJECTION" in debater
    assert "Stage 2.5" in critic and "portfolio_guard" in critic
    assert "devil-advocate-debater.md" in wf and "portfolio-guard" in wf
    ast.parse(wf.replace("await ", ""))
