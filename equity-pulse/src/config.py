"""Configuration loader for Equity Pulse."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback if dotenv absent
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "universe.yaml"
DATA_DIR = Path(os.environ["EP_DATA_DIR"]) if os.environ.get("EP_DATA_DIR") else PROJECT_ROOT / "data"
REPORTS_DIR = Path(os.environ["EP_REPORTS_DIR"]) if os.environ.get("EP_REPORTS_DIR") else PROJECT_ROOT / "reports"
CACHE_DB_PATH = DATA_DIR / "market_cache.db"
LEDGER_DB_PATH = DATA_DIR / "signal_ledger.db"
RESEARCH_CACHE_DB_PATH = DATA_DIR / "research_cache.db"


@dataclass(frozen=True)
class UniverseConfig:
    allowed_exchanges: set[str]
    excluded_quote_types: set[str]
    do_not_trade: set[str]
    min_market_cap: float = 50_000_000.0
    min_avg_dollar_vol_20d: float = 1_000_000.0
    min_price: float = 2.0
    micro_cap_upper: float = 300_000_000.0
    min_short_float_shares: float = 10_000_000.0
    baby_shelf_float_cap: float = 75_000_000.0
    dilution_lookback_days: int = 90
    cooldown_days: dict[int, int] = field(default_factory=lambda: {1: 3, 2: 10, 3: 30, 4: 10})
    bucket_4_leveraged_cooldown_days: int = 3
    sec_filing_override_hours: int = 24
    min_reward_risk_ratio: float = 2.0
    max_candidates_per_bucket: int = 6
    numeric_tolerance_pct: float = 0.02
    long_slots_per_bucket: int = 3
    short_slots_per_bucket: int = 3
    value_min_fcf_yield_ev: float = 0.07
    growth_min_ttm_rev_growth: float = 0.15
    max_net_debt_ebitda: float = 2.5
    ohlcv_chunk_size: int = 150
    max_pass2_enrich: int = 120
    smoke_tickers: list[str] = field(default_factory=list)
    # grading (step 5)
    grading_cost_per_side: float = 0.006  # unknown dollar volume pays the costliest tier
    # (min average daily dollar volume, cost per side); see universe.yaml grading.cost_tiers
    grading_cost_tiers: tuple[tuple[float, float], ...] = (
        (100_000_000.0, 0.001), (20_000_000.0, 0.002), (5_000_000.0, 0.0035), (0.0, 0.006))
    grading_horizon_days: dict[int, int] = field(default_factory=lambda: {1: 5, 2: 40, 3: 120, 4: 40})
    grading_benchmark: str = "IWM"
    grading_no_bar_days: int = 5
    grading_restate_max: float = 0.20
    # judging rule (step 6)
    judging_min_closed: int = 20
    judging_min_entry_dates: int = 10
    # LLM caps and model alias (step 7); the llm block is left out of the setup hash
    llm_model: str = "opus"
    llm_daily_cost_cap_usd: float = 25.00
    llm_daily_call_cap: int = 60
    # self-check (step 10)
    selfcheck_dry_runs: int = 5
    # Bucket 4: ETF & multi-asset rotation sleeve
    etf_sleeve_enabled: bool = True
    etf_min_avg_dollar_vol_20d: float = 5_000_000.0
    etf_max_leveraged_per_side: int = 1
    etf_universe: dict[str, list[str]] = field(default_factory=dict)

    @property
    def all_etf_tickers(self) -> list[str]:
        seen: list[str] = []
        for syms in self.etf_universe.values():
            for s in syms:
                u = str(s).upper()
                if u not in seen and u not in self.do_not_trade:
                    seen.append(u)
        return seen

    @property
    def etf_category_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for cat, syms in self.etf_universe.items():
            for s in syms:
                out[str(s).upper()] = str(cat)
        return out


def load_env(project_root: Path = PROJECT_ROOT) -> None:
    """Load .env from project root if present without overriding existing env vars."""
    env_file = project_root / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def load_universe_config(config_path: Path = CONFIG_PATH) -> UniverseConfig:
    """Parse config/universe.yaml into a typed UniverseConfig."""
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    liq = raw.get("liquidity", {})
    micro = raw.get("micro_cap", {})
    cd = raw.get("cooldown_trading_days", {})
    val = raw.get("validation", {})
    dual = raw.get("dual_strategy", {})
    fscan = raw.get("full_scan", {})
    grading = raw.get("grading", {})
    judging = raw.get("judging", {})
    llm = raw.get("llm", {})
    selfcheck = raw.get("selfcheck", {})
    etf_cfg = raw.get("etf_sleeve", {})
    horizon_raw = grading.get("horizon_days", {1: 5, 2: 40, 3: 120, 4: 40})
    tiers_raw = grading.get("cost_tiers")
    cost_tiers = (
        tuple((float(t[0]), float(t[1])) for t in tiers_raw) if tiers_raw else UniverseConfig.grading_cost_tiers
    )

    return UniverseConfig(
        allowed_exchanges={str(x).upper() for x in raw.get("allowed_exchanges", ["NYSE", "NASDAQ", "NYSE AMERICAN"])},
        excluded_quote_types={str(x).upper() for x in raw.get("excluded_quote_types", ["ETF", "MUTUALFUND", "INDEX"])},
        do_not_trade={str(x).upper() for x in raw.get("do_not_trade", [])},
        min_market_cap=float(liq.get("min_market_cap", 50_000_000)),
        min_avg_dollar_vol_20d=float(liq.get("min_avg_dollar_vol_20d", 1_000_000)),
        min_price=float(liq.get("min_price", 2.0)),
        micro_cap_upper=float(micro.get("upper_bound_market_cap", 300_000_000)),
        min_short_float_shares=float(micro.get("min_short_float_shares", 10_000_000)),
        baby_shelf_float_cap=float(micro.get("baby_shelf_float_cap", 75_000_000)),
        dilution_lookback_days=int(micro.get("dilution_lookback_days", 90)),
        cooldown_days={
            1: int(cd.get("bucket_1", 3)),
            2: int(cd.get("bucket_2", 10)),
            3: int(cd.get("bucket_3", 30)),
            4: int(cd.get("bucket_4", 10)),
        },
        bucket_4_leveraged_cooldown_days=int(cd.get("bucket_4_leveraged", 3)),
        sec_filing_override_hours=int(cd.get("sec_filing_override_hours", 24)),
        min_reward_risk_ratio=float(val.get("min_reward_risk_ratio", 2.0)),
        max_candidates_per_bucket=int(val.get("max_candidates_per_bucket", 6)),
        numeric_tolerance_pct=float(val.get("numeric_tolerance_pct", 0.02)),
        long_slots_per_bucket=int(dual.get("long_slots_per_bucket", 3)),
        short_slots_per_bucket=int(dual.get("short_slots_per_bucket", 3)),
        value_min_fcf_yield_ev=float(dual.get("value_min_fcf_yield_ev", 0.07)),
        growth_min_ttm_rev_growth=float(dual.get("growth_min_ttm_rev_growth", 0.15)),
        max_net_debt_ebitda=float(dual.get("max_net_debt_ebitda", 2.5)),
        ohlcv_chunk_size=int(fscan.get("ohlcv_chunk_size", 150)),
        max_pass2_enrich=int(fscan.get("max_pass2_enrich", 120)),
        smoke_tickers=[str(t).upper() for t in raw.get("smoke_tickers", [])],
        grading_cost_per_side=float(grading.get("cost_per_side", 0.006)),
        grading_cost_tiers=cost_tiers,
        grading_horizon_days={int(k): int(v) for k, v in horizon_raw.items()},
        grading_benchmark=str(grading.get("benchmark", "IWM")).upper(),
        grading_no_bar_days=int(grading.get("no_bar_days", 5)),
        grading_restate_max=float(grading.get("restate_max", 0.20)),
        judging_min_closed=int(judging.get("min_closed", 20)),
        judging_min_entry_dates=int(judging.get("min_entry_dates", 10)),
        llm_model=str(llm.get("model", "opus")),
        # EP_LLM_COST_CAP_USD / EP_LLM_CALL_CAP: test overrides, so the cap mechanics are tested at small values
        llm_daily_cost_cap_usd=float(os.environ.get("EP_LLM_COST_CAP_USD") or llm.get("daily_cost_cap_usd", 25.00)),
        llm_daily_call_cap=int(os.environ.get("EP_LLM_CALL_CAP") or llm.get("daily_call_cap", 60)),
        selfcheck_dry_runs=int(selfcheck.get("dry_runs", 5)),
        etf_sleeve_enabled=bool(etf_cfg.get("enabled", True)),
        etf_min_avg_dollar_vol_20d=float(etf_cfg.get("min_avg_dollar_vol_20d", 5_000_000)),
        etf_max_leveraged_per_side=int(etf_cfg.get("max_leveraged_per_side", 1)),
        etf_universe={
            str(cat): [str(s).upper() for s in (syms or [])]
            for cat, syms in (etf_cfg.get("universe") or {}).items()
        },
    )


FALLBACK_SEC_USER_AGENT = "EquityPulseResearch/0.1 (contact@example.com)"


def get_sec_user_agent(warn: bool = True) -> str:
    """Return SEC_USER_AGENT from the environment. The placeholder fallback is loud (fork Part B bug 4): the SEC
    asks for a real contact and may block a placeholder, so a missing .env must never pass silently."""
    load_env()
    ua = os.getenv("SEC_USER_AGENT", "").strip()
    if ua:
        return ua
    if warn:
        import sys

        print("warning: SEC_USER_AGENT is not set (.env missing?); using the placeholder "
              "'EquityPulseResearch/0.1 (contact@example.com)'. Set SEC_USER_AGENT='Name email@domain' in .env.",
              file=sys.stderr)
    return FALLBACK_SEC_USER_AGENT


class MissingSecUserAgent(RuntimeError):
    """SEC_USER_AGENT is empty or still the placeholder; the SEC blocks requests without a real contact."""


MISSING_SEC_USER_AGENT_MSG = ("SEC_USER_AGENT is not set: add a real contact address to .env, for example "
                              "SEC_USER_AGENT='Your Name you@example.org' (SEC blocks requests without one)")


def require_sec_user_agent() -> str:
    """The real SEC contact, or MissingSecUserAgent. Ingest calls this first, so a lost .env stops the run with one
    clear line instead of a day of 403s under the placeholder."""
    load_env()
    ua = os.getenv("SEC_USER_AGENT", "").strip()
    if not ua or "example.com" in ua.lower():
        raise MissingSecUserAgent(MISSING_SEC_USER_AGENT_MSG)
    return ua
