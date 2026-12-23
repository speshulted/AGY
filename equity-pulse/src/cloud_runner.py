"""Standalone cloud orchestrator for Equity Pulse (GitHub Actions / headless Linux/Windows).

Mirrors `workflows/daily_scan.py` (Stage 1 -> Stage 2 AI Analysts + Portfolio Analyst ->
Stage 2.5 Bull/Bear Debate -> Stage 3 Risk Critic -> Deterministic Repair & Validation ->
Ledger -> ToS Export -> HTML -> Discord/Mobile Push) without requiring a local IDE or PC.

Supports either Google Gemini (`GEMINI_API_KEY`) or Anthropic Claude (`ANTHROPIC_API_KEY`)
using standard `requests` (zero extra SDK dependencies), with automatic graceful fallback
to deterministic reports when no LLM key is configured. Strictly research-only.
"""

from __future__ import annotations

import base64
import concurrent.futures
import copy
import datetime as dt
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

from src.config import DATA_DIR, REPORTS_DIR, load_env
from src.ingest.news_grounding import fetch_ticker_news_headlines

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-20250514"
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
DEFAULT_OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"
DEFAULT_GITHUB_MODELS_MODEL = "meta/llama-3.3-70b-instruct"
GITHUB_MODELS_CHAT_URL = "https://models.github.ai/inference/chat/completions"
HORIZON = {1: "1-5d", 2: "2-8w", 3: "1-6m+", 4: "2-8w"}
_QUOTA_EXHAUSTED_MARKERS = (
    "exceeded your current quota",
    "quota exceeded",
    "billing details",
    "resource has been exhausted",
    "limit: 0",
    "daily limit",
)


def is_quota_exhausted_error(status: int, message: str) -> bool:
    """Return True when HTTP 429 indicates hard billing/daily quota exhaustion rather than transient RPM."""
    if int(status or 0) != 429:
        return False
    low = str(message or "").lower()
    return any(marker in low for marker in _QUOTA_EXHAUSTED_MARKERS)


def _prune_empty(obj: Any) -> Any:
    """Recursively drop None, empty strings, empty lists, and empty dicts while preserving 0 and False."""
    if isinstance(obj, dict):
        return {
            k: _prune_empty(v)
            for k, v in obj.items()
            if v is not None and v != "" and v != [] and v != {}
        }
    if isinstance(obj, list):
        return [_prune_empty(x) for x in obj]
    return obj


def estimate_llm_cost_usd(
    provider: str,
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    thought_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> float:
    """Estimate USD spend from API token counts using conservative per-1M public rates."""
    prov = (provider or "").lower()
    low = (model or "").lower()
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    cached_tok = max(0, int(cached_tokens))
    thought_tok = max(0, int(thought_tokens))
    cache_write_tok = max(0, int(cache_creation_tokens))

    if prov == "openai_compat":
        # Open-weight / local Ollama / GitHub Models / OpenRouter :free endpoints bill $0; hosted Groq Llama ~ $0.59/$0.79
        if ":free" in low or "ollama" in low or "local" in low or low.startswith("meta/") or low.startswith("deepseek/"):
            return 0.0
        in_rate, out_rate = 0.59, 0.79
        uncached_in = max(0, in_tok - cached_tok)
        return round((uncached_in * in_rate + cached_tok * in_rate * 0.5 + out_tok * out_rate) / 1_000_000.0, 6)

    if prov == "anthropic":
        if "opus" in low:
            in_rate, out_rate = 15.0, 75.0
        elif "haiku" in low:
            in_rate, out_rate = 0.80, 4.00
        else:
            in_rate, out_rate = 3.00, 15.00
        uncached_in = max(0, in_tok - cached_tok - cache_write_tok)
        cost = (
            uncached_in * in_rate
            + cache_write_tok * in_rate * 1.25
            + cached_tok * in_rate * 0.10
            + out_tok * out_rate
        ) / 1_000_000.0
        return round(cost, 6)

    # Gemini (promptTokenCount includes cachedContentTokenCount; thoughts bill at output rate)
    if "lite" in low:
        in_rate, out_rate = 0.10, 0.40
    elif "pro" in low:
        in_rate, out_rate = 1.25, 10.00
    else:
        in_rate, out_rate = 0.30, 2.50
    uncached_in = max(0, in_tok - cached_tok)
    cost = (
        uncached_in * in_rate
        + cached_tok * in_rate * 0.25
        + (out_tok + thought_tok) * out_rate
    ) / 1_000_000.0
    return round(cost, 6)


def compact_candidate_for_llm(cand: dict[str, Any]) -> dict[str, Any]:
    """Return a compact LLM digest of one candidate: strip raw `chain_quotes`, boilerplate
    `options_playbook.steps` (injected by Python `repair_report`), raw `metrics.recent_ohlc` bars,
    excess `sec.form4_transactions` beyond top 5 discretionary filings, and empty/null keys."""
    trimmed = copy.deepcopy(cand)
    opt = trimmed.get("options_flow")
    if isinstance(opt, dict):
        opt.pop("chain_quotes", None)
    pb = trimmed.get("options_playbook")
    if isinstance(pb, dict):
        pb.pop("steps", None)
    met = trimmed.get("metrics")
    if isinstance(met, dict):
        met.pop("recent_ohlc", None)
    sec = trimmed.get("sec")
    if isinstance(sec, dict) and isinstance(sec.get("form4_transactions"), list):
        txs = sec["form4_transactions"]
        disc = [t for t in txs if isinstance(t, dict) and t.get("is_discretionary")]
        sec["form4_transactions"] = (disc or txs)[:5]
    return _prune_empty(trimmed)


def detect_fallback_llm_config() -> dict[str, str] | None:
    """Resolve optional open-weight OpenAI-compatible fallback endpoint from environment variables."""
    load_env()
    explicit_url = os.environ.get("EP_FALLBACK_LLM_URL", "").strip()
    if explicit_url:
        return {
            "url": explicit_url,
            "api_key": os.environ.get("EP_FALLBACK_LLM_API_KEY", "").strip(),
            "model": os.environ.get("EP_FALLBACK_LLM_MODEL", "").strip() or DEFAULT_GROQ_MODEL,
        }
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if groq_key:
        return {
            "url": "https://api.groq.com/openai/v1/chat/completions",
            "api_key": groq_key,
            "model": os.environ.get("EP_GROQ_MODEL", "").strip() or DEFAULT_GROQ_MODEL,
        }
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if or_key:
        return {
            "url": "https://openrouter.ai/api/v1/chat/completions",
            "api_key": or_key,
            "model": os.environ.get("EP_OPENROUTER_MODEL", "").strip() or DEFAULT_OPENROUTER_MODEL,
        }
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh_enabled = os.environ.get("EP_ENABLE_GITHUB_MODELS_FALLBACK", "").strip().lower() in ("1", "true", "yes", "on")
    if gh_enabled and gh_token:
        return {
            "url": GITHUB_MODELS_CHAT_URL,
            "api_key": gh_token,
            "model": os.environ.get("EP_GITHUB_MODELS_MODEL", "").strip() or DEFAULT_GITHUB_MODELS_MODEL,
        }
    return None


def compact_portfolio_for_llm(brief_in: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the portfolio brief input with raw `chain_quotes` stripped from positions."""
    trimmed = copy.deepcopy(brief_in)
    port = trimmed.get("portfolio")
    if isinstance(port, dict):
        for pos in port.get("core_positions") or []:
            if isinstance(pos, dict) and isinstance(pos.get("options_flow"), dict):
                pos["options_flow"].pop("chain_quotes", None)
    return trimmed


def compact_critic_payload(payload: dict[str, Any], keep_ids: set[int]) -> dict[str, Any]:
    """Build the trimmed Stage 3 critic view: only written-up candidates, no raw `chain_quotes`,
    and scorecard fields that judge shorts against holding IWM removed."""
    buckets = {
        k: [compact_candidate_for_llm(c) for c in (v or []) if id(c) in keep_ids]
        for k, v in (payload.get("buckets") or {}).items()
    }
    view = dict(payload, buckets=buckets)
    sc = copy.deepcopy(view.get("scorecard") or {})
    for entry in (sc.get("buckets") or {}).values():
        if isinstance(entry, dict):
            for k in ("pct_beat", "n_beat", "mean_excess"):
                entry.pop(k, None)
            if isinstance(entry.get("short"), dict):
                entry["short"].pop("mean", None)
            cur = entry.get("current_setup")
            if isinstance(cur, dict):
                entry["current_setup"] = {k: cur.get(k) for k in ("since", "since_text") if k in cur}
    view["scorecard"] = sc
    return view


def dump_compact_json(obj: Any) -> str:
    """Serialize JSON compactly without indentation whitespace to minimize LLM prompt tokens."""
    return json.dumps(obj, separators=(",", ":"), default=str)


def _split_marker_sections(text: str, markers: tuple[str, ...]) -> dict[str, str]:
    """Extract named `=== MARKER ===` sections from a batched LLM response."""
    if not text:
        return {}
    pat = re.compile(
        r"^[ \t]*===\s*(" + "|".join(re.escape(m) for m in markers) + r")\s*===[ \t]*$",
        re.MULTILINE | re.IGNORECASE,
    )
    matches = list(pat.finditer(text))
    if not matches:
        return {}
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        name = m.group(1).upper()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            out[name] = body
    return out


def _split_ticker_sections(text: str, tickers: list[str]) -> dict[str, str]:
    """Split a batched per-ticker LLM response back into `{TICKER: section_text}`."""
    cleaned = _strip_code_fence(text or "")
    if not cleaned:
        return {}
    wanted = [str(t).strip().upper() for t in tickers if str(t).strip()]
    wanted_set = set(wanted)
    if len(wanted) == 1:
        # Strip optional leading `=== TICKER: SYM ===` wrapper for single-item batches
        only = re.sub(r"^\s*===\s*TICKER:\s*[A-Z0-9.\-]+\s*===\s*\n?", "", cleaned, count=1, flags=re.IGNORECASE).strip()
        return {wanted[0]: only} if only else {}

    # Strategy 1: explicit `=== TICKER: SYM ===` delimiters
    delim_re = re.compile(r"^[ \t]*===\s*TICKER:\s*([A-Z0-9.\-]+)\s*===[ \t]*$", re.MULTILINE | re.IGNORECASE)
    matches = [m for m in delim_re.finditer(cleaned) if m.group(1).upper() in wanted_set]
    if matches:
        out: dict[str, str] = {}
        for i, m in enumerate(matches):
            sym = m.group(1).upper()
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(cleaned)
            body = cleaned[start:end].strip()
            if body:
                out[sym] = body
        return out

    # Strategy 2: fallback on first Evidence / Debate / DROPPED header per ticker
    alt_re = re.compile(
        r"^(?:####\s*(?:Evidence|Adversarial Debate)\s*[—\-–:]+\s*|DROPPED:\s*)([A-Z0-9.\-]+)\b",
        re.MULTILINE | re.IGNORECASE,
    )
    seen_order: list[tuple[str, int]] = []
    seen_syms: set[str] = set()
    for m in alt_re.finditer(cleaned):
        sym = m.group(1).upper()
        if sym in wanted_set and sym not in seen_syms:
            seen_syms.add(sym)
            seen_order.append((sym, m.start()))
    if seen_order:
        out = {}
        for i, (sym, start) in enumerate(seen_order):
            end = seen_order[i + 1][1] if i + 1 < len(seen_order) else len(cleaned)
            body = cleaned[start:end].strip()
            if body:
                out[sym] = body
        return out
    return {}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def materialize_cloud_data_files(data_dir: Path | None = None) -> dict[str, bool]:
    """Decode optional base64-encoded personal data files from environment secrets into `data/`.

    Never prints or logs secret values. Used by GitHub Actions so personal portfolio CSVs and
    Schwab OAuth tokens stay strictly out of Git commits.
    """
    target_dir = Path(data_dir or DATA_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    mapping = (
        ("EP_POSITIONS_CSV_B64", "positions.csv", False),
        ("EP_ORDERS_CSV_B64", "orders.csv", False),
        ("EP_REMINDERS_JSON_B64", "reminders.json", False),
        ("EP_SCHWAB_TOKENS_B64", "schwab_tokens.json", True),
    )
    written: dict[str, bool] = {}
    for env_key, fname, restricted in mapping:
        raw_b64 = os.environ.get(env_key, "").strip()
        if not raw_b64:
            written[fname] = False
            continue
        try:
            decoded = base64.b64decode(raw_b64)
            out_path = target_dir / fname
            tmp = out_path.with_name(out_path.name + ".tmp")
            tmp.write_bytes(decoded)
            if restricted:
                try:
                    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
            os.replace(tmp, out_path)
            written[fname] = True
        except Exception:
            written[fname] = False
    return written


def detect_llm_provider() -> tuple[str | None, str | None, str | None]:
    """Return `(provider, api_key, model_id)` from environment/`.env` (`gemini` or `anthropic`)."""
    load_env()
    pref = os.environ.get("EP_CLOUD_LLM_PROVIDER", "").strip().lower()
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
    ant_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    override_model = os.environ.get("EP_CLOUD_LLM_MODEL", "").strip()

    if pref == "anthropic" and ant_key:
        return "anthropic", ant_key, override_model or os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_ANTHROPIC_MODEL
    if pref == "gemini" and gem_key:
        return "gemini", gem_key, override_model or os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    if gem_key:
        return "gemini", gem_key, override_model or os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    if ant_key:
        return "anthropic", ant_key, override_model or os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_ANTHROPIC_MODEL
    return None, None, None


class CloudLlmClient:
    """Minimal REST client for Gemini or Anthropic text generation (zero extra SDKs)."""

    def __init__(
        self,
        provider: str,
        api_key: str,
        model: str,
        *,
        timeout: float = 120.0,
        session: requests.Session | None = None,
        retry_sleep: Callable[[float], None] | None = None,
        base_url: str | None = None,
        fallback_config: dict[str, str] | None = None,
    ) -> None:
        self.provider = provider
        self.api_key = api_key
        self.base_url = str(base_url or "").strip()
        self.fallback_config = dict(fallback_config) if fallback_config else None
        clean_model = str(model or "").strip().strip("'\"")
        if provider == "gemini" and clean_model.startswith("models/"):
            clean_model = clean_model[len("models/") :]
        self.model = clean_model
        self.active_model = clean_model
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self._sleep = retry_sleep or time.sleep
        self._discovered_gemini_models: list[str] | None = None
        self._usage_lock = threading.Lock()
        self.usage_records: list[dict[str, Any]] = []
        self.quota_exhausted: bool = False
        self.quota_error_message: str | None = None

    def _openai_compat_once(
        self,
        url: str,
        api_key: str,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
        *,
        role: str | None = None,
        ticker: str | None = None,
    ) -> str:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body: dict[str, Any] = {
            "model": model_name,
            "temperature": 0.2,
            "max_tokens": int(max_tokens),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = self.session.post(url, headers=headers, json=body, timeout=self.timeout)
            status = getattr(resp, "status_code", 200)
            if status >= 400:
                msg = ""
                try:
                    err_obj = resp.json().get("error") or {}
                    msg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)[:200]
                except Exception:
                    msg = str(getattr(resp, "text", "") or "")[:200]
                raise RuntimeError(f"OpenAI-compat ({model_name}) HTTP {status}: {msg or 'request failed'}")
            resp.raise_for_status()
        except requests.RequestException as exc:
            raise RuntimeError(f"OpenAI-compat ({model_name}) request failed ({type(exc).__name__})") from None
        data = resp.json()
        choices = data.get("choices") or []
        msg_obj = (choices[0].get("message") or {}) if choices else {}
        text = str(msg_obj.get("content") or "").strip()
        if not text:
            raise RuntimeError(f"OpenAI-compat ({model_name}) returned empty text")
        usage = data.get("usage") or {}
        if isinstance(usage, dict):
            in_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            details = usage.get("prompt_tokens_details") or {}
            cached_tok = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            tot_tok = int(usage["total_tokens"]) if usage.get("total_tokens") is not None else (in_tok + out_tok)
            self._record_usage(
                model_name=model_name,
                role=role,
                ticker=ticker,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cached_tok,
                total_tokens=tot_tok,
                provider_override="openai_compat",
            )
        self.active_model = model_name
        return text

    def _record_usage(
        self,
        *,
        model_name: str,
        role: str | None,
        ticker: str | None,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        thought_tokens: int = 0,
        cache_creation_tokens: int = 0,
        total_tokens: int | None = None,
        provider_override: str | None = None,
    ) -> None:
        prov = provider_override or self.provider
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        cached_tok = max(0, int(cached_tokens))
        thought_tok = max(0, int(thought_tokens))
        tot_tok = int(total_tokens) if total_tokens is not None else (in_tok + out_tok + thought_tok)
        cost_usd = estimate_llm_cost_usd(
            prov,
            model_name,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            thought_tokens=thought_tok,
            cache_creation_tokens=cache_creation_tokens,
        )
        rec: dict[str, Any] = {
            "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "provider": prov,
            "model": model_name,
            "role": role or "llm",
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cached_tok,
            "thought_tokens": thought_tok,
            "total_tokens": tot_tok,
            "total_cost_usd": cost_usd,
        }
        if ticker:
            rec["ticker"] = ticker
        with self._usage_lock:
            self.usage_records.append(rec)

    def usage_summary(self) -> dict[str, Any]:
        """Aggregate token counts and estimated USD spend across all completed calls."""
        with self._usage_lock:
            recs = list(self.usage_records)
        by_role: dict[str, dict[str, Any]] = {}
        for r in recs:
            role = str(r.get("role") or "llm")
            bucket = by_role.setdefault(
                role,
                {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "thought_tokens": 0, "cost_usd": 0.0},
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += int(r.get("input_tokens") or 0)
            bucket["output_tokens"] += int(r.get("output_tokens") or 0)
            bucket["cached_tokens"] += int(r.get("cached_tokens") or 0)
            bucket["thought_tokens"] += int(r.get("thought_tokens") or 0)
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(r.get("total_cost_usd") or 0.0), 6)
        return {
            "calls": len(recs),
            "input_tokens": sum(int(r.get("input_tokens") or 0) for r in recs),
            "output_tokens": sum(int(r.get("output_tokens") or 0) for r in recs),
            "cached_tokens": sum(int(r.get("cached_tokens") or 0) for r in recs),
            "thought_tokens": sum(int(r.get("thought_tokens") or 0) for r in recs),
            "total_tokens": sum(int(r.get("total_tokens") or 0) for r in recs),
            "cost_usd": round(sum(float(r.get("total_cost_usd") or 0.0) for r in recs), 6),
            "by_role": by_role,
        }

    def _discover_gemini_models(self) -> list[str]:
        """Query Google's live `/v1beta/models` catalog once if configured models return 404."""
        if self._discovered_gemini_models is not None:
            return self._discovered_gemini_models
        found: list[str] = []
        try:
            get_fn = getattr(self.session, "get", None)
            if callable(get_fn):
                resp = get_fn(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": self.api_key},
                    timeout=min(self.timeout, 20.0),
                )
                if getattr(resp, "status_code", 200) < 400:
                    models_raw = (resp.json() or {}).get("models") or []
                    scored: list[tuple[tuple[int, int, int], str]] = []
                    for m in models_raw:
                        methods = m.get("supportedGenerationMethods") or []
                        if "generateContent" not in methods:
                            continue
                        raw_name = str(m.get("name") or "").removeprefix("models/")
                        low = raw_name.lower()
                        if not low.startswith("gemini-") or any(
                            skip in low for skip in ("embedding", "imagen", "image", "veo", "tts", "audio", "live", "robotics", "computer-use")
                        ):
                            continue
                        ver_m = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
                        major = int(ver_m.group(1)) if ver_m else 0
                        minor = int(ver_m.group(2) or 0) if ver_m else 0
                        # Prefer fast stable flash models first (avoid 20-min timeouts from heavy reasoning models),
                        # then pro/other models as fallback.
                        is_flash = "flash" in low and "lite" not in low
                        tier = 4 if is_flash else (2 if "pro" in low else 1)
                        if "exp" in low or "preview" in low:
                            tier -= 1
                        scored.append(((tier, major, minor), raw_name))
                    scored.sort(key=lambda item: item[0], reverse=True)
                    found = [name for _, name in scored[:6]]
        except Exception:
            found = []
        self._discovered_gemini_models = found
        return found

    def _gemini_once(
        self,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
        *,
        use_thinking_budget: bool = True,
        enable_search: bool = False,
        role: str | None = None,
        ticker: str | None = None,
    ) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        # Modern Gemini thinking models count reasoning tokens inside maxOutputTokens; cap thinkingBudget
        # and keep an 8192-token floor so visible Markdown output is never truncated to empty.
        out_tokens = max(int(max_tokens) + 4096, 8192)
        gen_cfg: dict[str, Any] = {"temperature": 0.2, "maxOutputTokens": out_tokens}
        if use_thinking_budget:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 1024 if int(max_tokens) <= 3000 else 2048}
        body: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }
        if enable_search:
            body["tools"] = [{"google_search": {}}]
        resp = self.session.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            json=body,
            timeout=self.timeout,
        )
        status = getattr(resp, "status_code", 200)
        if status == 400 and enable_search:
            # Some Gemini tiers or older models reject google_search grounding; retry cleanly without tools.
            return self._gemini_once(
                model_name, system_prompt, user_prompt, max_tokens,
                use_thinking_budget=use_thinking_budget, enable_search=False, role=role, ticker=ticker,
            )
        if status == 400 and use_thinking_budget:
            # Some older/non-thinking Gemini models reject thinkingConfig; retry cleanly without it.
            return self._gemini_once(
                model_name, system_prompt, user_prompt, max_tokens,
                use_thinking_budget=False, enable_search=enable_search, role=role, ticker=ticker,
            )
        if status >= 400:
            api_msg = ""
            try:
                err_obj = resp.json().get("error") or {}
                api_msg = str(err_obj.get("message") or "")[:200]
            except Exception:
                api_msg = str(getattr(resp, "text", "") or "")[:200]
            exc = requests.HTTPError(f"Gemini ({model_name}) HTTP {status}: {api_msg or 'request failed'}")
            exc.response = resp  # type: ignore[assignment]
            raise exc
        resp.raise_for_status()
        data = resp.json()
        cands = data.get("candidates") or []
        if not cands:
            raise RuntimeError(f"Gemini ({model_name}) returned no candidates")
        parts = ((cands[0].get("content") or {}).get("parts") or [])
        text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
        if not text:
            text = "".join(str(p.get("text") or "") for p in parts).strip()
        if not text:
            raise RuntimeError(f"Gemini ({model_name}) returned empty text")
        meta = data.get("usageMetadata") or {}
        if isinstance(meta, dict):
            self._record_usage(
                model_name=model_name,
                role=role,
                ticker=ticker,
                input_tokens=int(meta.get("promptTokenCount") or 0),
                output_tokens=int(meta.get("candidatesTokenCount") or 0),
                cached_tokens=int(meta.get("cachedContentTokenCount") or 0),
                thought_tokens=int(meta.get("thoughtsTokenCount") or 0),
                total_tokens=int(meta["totalTokenCount"]) if meta.get("totalTokenCount") is not None else None,
            )
        self.active_model = model_name
        return text

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int = 4096,
        role: str | None = None,
        ticker: str | None = None,
        enable_search: bool = False,
    ) -> str:
        if self.provider == "openai_compat":
            if not self.base_url:
                raise ValueError("OpenAI-compatible provider requires base_url")
            return self._openai_compat_once(
                self.base_url, self.api_key, self.model, system_prompt, user_prompt, max_tokens,
                role=role, ticker=ticker,
            )

        if self.provider == "gemini":
            with self._usage_lock:
                already_exhausted = self.quota_exhausted
                exhausted_msg = self.quota_error_message
            if already_exhausted:
                if self.fallback_config:
                    return self._openai_compat_once(
                        self.fallback_config["url"],
                        self.fallback_config.get("api_key", ""),
                        self.fallback_config["model"],
                        system_prompt, user_prompt, max_tokens,
                        role=role, ticker=ticker,
                    )
                raise RuntimeError(exhausted_msg or "Gemini quota exhausted (circuit breaker active)")

            static_fallbacks = ("gemini-3.5-flash", "gemini-3.8-flash", "gemini-2.5-flash")
            candidates: list[str] = []
            for m in (self.active_model, self.model, *static_fallbacks):
                if m and m not in candidates:
                    candidates.append(m)
            tried: set[str] = set()
            last_err: Exception | None = None
            idx = 0
            discovered_added = False
            while idx < len(candidates):
                model_name = candidates[idx]
                idx += 1
                if model_name in tried:
                    continue
                tried.add(model_name)
                for attempt, wait_sec in enumerate((15.0, 35.0, 0.0)):
                    try:
                        return self._gemini_once(
                            model_name, system_prompt, user_prompt, max_tokens,
                            enable_search=enable_search, role=role, ticker=ticker,
                        )
                    except requests.HTTPError as exc:
                        last_err = exc
                        status = getattr(getattr(exc, "response", None), "status_code", 0)
                        if is_quota_exhausted_error(status, str(exc)):
                            with self._usage_lock:
                                self.quota_exhausted = True
                                self.quota_error_message = str(exc)
                            if self.fallback_config:
                                return self._openai_compat_once(
                                    self.fallback_config["url"],
                                    self.fallback_config.get("api_key", ""),
                                    self.fallback_config["model"],
                                    system_prompt, user_prompt, max_tokens,
                                    role=role, ticker=ticker,
                                )
                            raise RuntimeError(str(exc)) from None
                        if status in (429, 503) and wait_sec > 0:
                            self._sleep(wait_sec)
                            continue
                        if status in (400, 404) and not discovered_added:
                            discovered_added = True
                            for dm in self._discover_gemini_models():
                                if dm not in tried and dm not in candidates:
                                    candidates.append(dm)
                        if status in (400, 404, 429, 503):
                            break
                        raise RuntimeError(str(exc)) from None
                    except requests.RequestException as exc:
                        last_err = RuntimeError(f"Gemini ({model_name}) network error ({type(exc).__name__})")
                        if attempt == 0:
                            self._sleep(2.0)
                            continue
                        break
                    except Exception as exc:
                        last_err = exc
                        break
            raise RuntimeError(str(last_err) if last_err else "Gemini generation failed") from None

        if self.provider == "anthropic":
            url = "https://api.anthropic.com/v1/messages"
            body = {
                "model": self.model,
                "max_tokens": int(max_tokens),
                "temperature": 0.2,
                "system": [
                    {
                        "type": "text",
                        "text": system_prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [{"role": "user", "content": user_prompt}],
            }
            try:
                resp = self.session.post(
                    url,
                    headers={
                        "x-api-key": self.api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=body,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
            except requests.RequestException as exc:
                raise RuntimeError(f"Anthropic request failed ({type(exc).__name__})") from None
            data = resp.json()
            blocks = data.get("content") or []
            text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text").strip()
            if not text:
                raise RuntimeError("Anthropic returned empty text")
            usage = data.get("usage") or {}
            if isinstance(usage, dict):
                uncached_in = int(usage.get("input_tokens") or 0)
                cache_write = int(usage.get("cache_creation_input_tokens") or 0)
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                self._record_usage(
                    model_name=self.model,
                    role=role,
                    ticker=ticker,
                    input_tokens=uncached_in + cache_write + cache_read,
                    output_tokens=out_tok,
                    cached_tokens=cache_read,
                    cache_creation_tokens=cache_write,
                    total_tokens=uncached_in + cache_write + cache_read + out_tok,
                )
            return text

        raise ValueError(f"Unsupported LLM provider: {self.provider}")


def _json_tail(text: str) -> dict[str, Any] | None:
    for start in [m.start() for m in re.finditer(r"^\{", text, re.MULTILINE)][::-1]:
        try:
            obj = json.loads(text[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _run_cli(cli_args: list[Any], *, repo_root: Path, check: bool = True) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "src.cli", *[str(a) for a in cli_args]],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 and check:
        raise RuntimeError(f"CLI {cli_args[0]} failed (exit {proc.returncode}): {(err or out)[-400:]}")
    return proc.returncode, out, err


def _plain_page(
    run_date: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    portfolio_md: str | None = None,
    assessment_md: str | None = None,
    reminders_md: str | None = None,
    open_check_md: str | None = None,
) -> str:
    acc = (payload or {}).get("previous_day_accuracy") or {}
    prior = acc.get("plain_english_summary") or "No prior-day recommendations were recorded."
    parts = [
        f"# Equity Pulse Daily Research Brief — {run_date}\n",
        "## Plain-English Summary\n" + summary + "\n",
        "## Prior-Day Recommendation Accuracy Review\n" + prior + "\n",
    ]
    if open_check_md:
        parts.append("## Open Picks Check\n" + open_check_md.strip() + "\n")
    if portfolio_md:
        parts.append("## Portfolio Action Plan\n" + portfolio_md.strip() + "\n")
    if assessment_md:
        parts.append("## Performance Assessment\n" + assessment_md.strip() + "\n")
    if reminders_md:
        parts.append("## Scheduled Reminders\n" + reminders_md.strip() + "\n")
    parts += [
        "## Investing Recommendations (Long)\nNo Investing (Long) setups today.\n",
        "## Short Recommendations\nNo Short setups today.\n",
    ]
    return "\n".join(parts)


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\n", "", s, count=1)
        s = re.sub(r"\n```\s*$", "", s)
    return s.strip()


def run_cloud_daily(
    *,
    run_date: str | None = None,
    smoke: bool = False,
    tickers: str | None = None,
    dry_run_notify: bool = False,
    max_writeups: int = 18,
    max_workers: int = 4,
    batch_mode: bool | None = None,
    data_dir: Path | None = None,
    reports_dir: Path | None = None,
    llm_client: Any | None = None,
    cli_runner: Callable[..., tuple[int, str, str]] | None = None,
    news_fetcher: Callable[..., dict[str, list[dict[str, str]]]] | None = None,
) -> dict[str, Any]:
    """Execute the full Equity Pulse daily pipeline headlessly for cloud CI (GitHub Actions)."""
    load_env()
    repo = _repo_root()
    date_str = run_date or dt.date.today().isoformat()
    d_dir = Path(data_dir or DATA_DIR)
    r_dir = Path(reports_dir or REPORTS_DIR)
    r_dir.mkdir(parents=True, exist_ok=True)
    work_dir = d_dir / "work" / date_str
    work_dir.mkdir(parents=True, exist_ok=True)

    materialized = materialize_cloud_data_files(d_dir)
    runner = cli_runner or (lambda a, check=True: _run_cli(a, repo_root=repo, check=check))

    provider, api_key, model_id = detect_llm_provider()
    fallback_cfg = detect_fallback_llm_config()
    llm = llm_client
    if llm is None and provider and api_key and model_id:
        llm = CloudLlmClient(provider, api_key, model_id, fallback_config=fallback_cfg)
    elif llm is None and fallback_cfg:
        provider, model_id = "openai_compat", fallback_cfg["model"]
        llm = CloudLlmClient(
            "openai_compat", fallback_cfg.get("api_key", ""), fallback_cfg["model"], base_url=fallback_cfg["url"]
        )
    model_label = f"cloud-{provider}-{model_id}" if (llm is not None and provider) else "cloud-deterministic"

    candidates_path = d_dir / f"candidates_{date_str}.json"
    portfolio_csv = d_dir / "positions.csv"
    orders_csv = d_dir / "orders.csv"
    portfolio_json = d_dir / f"portfolio_{date_str}.json"
    report_path = r_dir / f"{date_str}.md"
    dry_args = ["--dry-run"] if dry_run_notify else []

    # ---- Stage 1: Deterministic Grade, Ingest, Screen, Enrich, Sync, Portfolio ----
    rc_g, _, _ = runner(["grade-ledger", "--date", date_str], check=False)
    grade_failed = rc_g != 0

    assessment_file = work_dir / "performance_assessment.md"
    assessment_text = None
    rc_a, a_out, _ = runner(["assess-performance", "--date", date_str, "--if-due", "--out-md", assessment_file], check=False)
    a_res = _json_tail(a_out) if rc_a == 0 else None
    if a_res and a_res.get("ran") and assessment_file.exists():
        assessment_text = assessment_file.read_text(encoding="utf-8").strip()

    ingest_args: list[Any] = ["ingest", "--date", date_str]
    if smoke:
        ingest_args.append("--smoke")
    if tickers:
        ingest_args += ["--tickers", tickers]
    rc_i, i_out, i_err = runner(ingest_args, check=False)
    stats = _json_tail(i_out) if rc_i == 0 else None
    outage = None
    if rc_i != 0 or not stats:
        outage = f"ingest failed ({(i_err or i_out)[-200:]})"
    else:
        uni, wb = stats.get("universe_scanned"), stats.get("pass1_ohlcv_loaded")
        if not uni or wb is None or float(wb) / float(uni) < 0.5:
            outage = f"only {wb} of {uni} stocks got prices"

    if outage:
        report_path.write_text(
            _plain_page(date_str, f"Today's market data could not be loaded ({outage}), so there is no research brief today."),
            encoding="utf-8",
        )
        runner(["render-html", "--report", report_path, "--banner", f"Data feed outage on {date_str}: {outage}."], check=False)
        runner(["notify", "--report", report_path, *dry_args], check=False)
        return {"ok": False, "outcome": "outage", "outage": outage, "report_path": str(report_path)}

    runner(["screen", "--date", date_str], check=True)
    runner(["enrich", "--candidates", candidates_path, "--only-if-missing", "--budget-sec", 600], check=False)
    runner(["record-shadow", "--candidates", candidates_path, "--date", date_str], check=False)

    # Read-only Schwab live account sync (non-fatal if 7-day token expired while traveling)
    if (d_dir / "schwab_tokens.json").exists():
        runner(["schwab-sync", "--positions", portfolio_csv, "--orders", orders_csv], check=False)

    portfolio_fallback_md = work_dir / "portfolio_fallback.md"
    has_portfolio = False
    if portfolio_csv.exists():
        p_cmd: list[Any] = [
            "analyze-portfolio", "--date", date_str, "--positions", portfolio_csv,
            "--candidates", candidates_path, "--output", portfolio_json, "--write-markdown", portfolio_fallback_md,
        ]
        if orders_csv.exists():
            p_cmd += ["--orders", orders_csv]
        rc_p, _, _ = runner(p_cmd, check=False)
        has_portfolio = rc_p == 0 and portfolio_json.exists()

    guard_cmd: list[Any] = ["portfolio-guard", "--candidates", candidates_path]
    if has_portfolio:
        guard_cmd += ["--portfolio", portfolio_json]
    runner(guard_cmd, check=False)

    reminders_file = work_dir / "scheduled_reminders.md"
    reminders_text = None
    rem_cmd: list[Any] = ["reminders", "check-due", "--date", date_str, "--out-md", reminders_file, "--mark-triggered"]
    if has_portfolio:
        rem_cmd += ["--portfolio", portfolio_json]
    rc_r, r_out, _ = runner(rem_cmd, check=False)
    r_res = _json_tail(r_out) if rc_r == 0 else None
    if r_res and r_res.get("due_count") and reminders_file.exists():
        reminders_text = reminders_file.read_text(encoding="utf-8").strip()

    schwab_reauth_md = work_dir / "schwab_reauth.md"
    in_github_actions = bool(os.environ.get("GITHUB_REPOSITORY", "").strip())
    sr_cmd: list[Any] = ["schwab-reauth-check", "--out-md", schwab_reauth_md, *dry_args]
    if not in_github_actions:
        sr_cmd.append("--notify")
    rc_sr, sr_out, _ = runner(sr_cmd, check=False)
    sr_res = _json_tail(sr_out) if rc_sr == 0 else None
    if in_github_actions:
        try:
            from src.schwab_remote_reauth import trigger_if_due

            trigger_if_due(
                token_path=d_dir / "schwab_tokens.json",
                state_path=d_dir / "schwab_reauth_alert_state.json",
                dry_run=dry_run_notify,
            )
        except Exception:
            pass
    if sr_res and sr_res.get("reauth_needed") and schwab_reauth_md.exists():
        sr_txt = schwab_reauth_md.read_text(encoding="utf-8").strip()
        if sr_txt:
            reminders_text = (reminders_text + "\n" + sr_txt) if reminders_text else sr_txt
            reminders_file.write_text(reminders_text + "\n", encoding="utf-8")

    payload = json.loads(candidates_path.read_text(encoding="utf-8"))
    cands = [c for k in ("bucket_1", "bucket_2", "bucket_3", "bucket_4") for c in (payload.get("buckets", {}).get(k) or [])]
    ordered = sorted(cands, key=lambda c: -float(c.get("score") or 0.0))
    written, over = ordered[:max_writeups], ordered[max_writeups:]
    port_args = ["--portfolio", portfolio_json] if has_portfolio else []
    use_batch = (
        bool(batch_mode)
        if batch_mode is not None
        else os.environ.get("EP_CLOUD_BATCH_MODE", "1").strip().lower() not in ("0", "false", "no", "off")
    )
    # Default search grounding to OFF because free Stage 1 Finnhub/Yahoo RSS news is attached below;
    # opt in to paid Gemini google_search via EP_CLOUD_ENABLE_SEARCH=1.
    search_grounding = os.environ.get("EP_CLOUD_ENABLE_SEARCH", "0").strip().lower() in ("1", "true", "yes", "on")

    _, op_out, _ = runner(["open-picks", "--date", date_str, "--limit", 30], check=False)
    open_picks = (_json_tail(op_out) or {}).get("open_picks") or []

    # Free deterministic Stage 1 news grounding (Finnhub free tier + Yahoo RSS fallback) for candidates & open picks.
    # Skipped in hermetic unit tests unless `news_fetcher` is explicitly supplied.
    news_by_ticker: dict[str, list[dict[str, str]]] = {}
    news_tickers = [str(c.get("ticker") or "") for c in written] + [str(p.get("ticker") or "") for p in open_picks]
    if llm is not None and news_tickers and (news_fetcher is not None or cli_runner is None):
        fetcher = news_fetcher or fetch_ticker_news_headlines
        try:
            news_by_ticker = fetcher(news_tickers, date_str) or {}
        except Exception:
            news_by_ticker = {}

    def _cand_for_llm(c: dict[str, Any]) -> dict[str, Any]:
        trimmed = compact_candidate_for_llm(c)
        sym = str(c.get("ticker") or "").upper()
        if sym in news_by_ticker:
            trimmed["recent_news"] = news_by_ticker[sym]
        return trimmed

    def _open_picks_for_llm() -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        for p in open_picks:
            item = dict(p)
            sym = str(p.get("ticker") or "").upper()
            if sym in news_by_ticker:
                item["recent_news"] = news_by_ticker[sym]
            enriched.append(item)
        return enriched

    specs_dir = repo / ".agents" / "agents"
    rules_text = (repo / ".agents" / "AGENTS.md").read_text(encoding="utf-8")
    llm_calls = 0
    critic_skipped = False
    llm_errors: list[str] = []
    validator_errors: list[str] = []

    # Helper to load agent spec cleanly
    def _spec(name: str) -> str:
        return (specs_dir / name).read_text(encoding="utf-8")

    def _call_llm(
        sys_p: str,
        usr_p: str,
        *,
        max_tokens: int,
        role: str,
        ticker: str | None = None,
        enable_search: bool = False,
    ) -> str:
        assert llm is not None
        if isinstance(llm, CloudLlmClient):
            return llm.generate(
                sys_p, usr_p, max_tokens=max_tokens, role=role, ticker=ticker, enable_search=enable_search
            )
        return llm.generate(sys_p, usr_p, max_tokens=max_tokens)

    # Call 1 (Batched): Portfolio Action Plan + Open Picks Check (combined in 1 call when both exist in batch_mode)
    open_check_text: str | None = None
    open_file = work_dir / "open_picks_check.md"
    port_text = portfolio_fallback_md.read_text(encoding="utf-8").strip() if portfolio_fallback_md.exists() else None
    port_brief_in: dict[str, Any] | None = None
    if has_portfolio and llm is not None:
        try:
            port_data = json.loads(portfolio_json.read_text(encoding="utf-8"))
            port_brief_in = compact_portfolio_for_llm({
                "run_date": date_str,
                "macro": payload.get("macro"),
                "portfolio": {
                    k: port_data[k]
                    for k in ("account_label", "csv_as_of", "orders_source", "taxable_account", "core_min_usd", "summary",
                              "risk_diagnostics", "core_positions", "small_cleanup_groups")
                    if k in port_data
                },
            })
        except Exception as exc:
            llm_errors.append(f"portfolio_load: {exc}")

    if llm is not None and use_batch and port_brief_in is not None and open_picks:
        try:
            combo_sys = (
                _spec("portfolio-analyst.md")
                + "\n\n---\n\n"
                + _spec("open-picks-checker.md")
                + "\n\n---\n\n"
                + rules_text
            )
            combo_usr = (
                "Produce BOTH sections below in a single response using the EXACT marker lines:\n"
                "=== PORTFOLIO_ACTION_PLAN ===\n"
                "(Markdown body for `## Portfolio Action Plan`, no `#`, `##`, or `###` headings)\n\n"
                "=== OPEN_PICKS_CHECK ===\n"
                "(Markdown bullets checking each open pick for material breaking news using `recent_news`)\n\n"
                "# portfolio JSON\n```json\n" + dump_compact_json(port_brief_in) + "\n```\n\n"
                "# open picks JSON\n```json\n"
                + dump_compact_json({"run_date": date_str, "open_picks": _open_picks_for_llm()}) + "\n```"
            )
            combo_out = _call_llm(
                combo_sys, combo_usr, max_tokens=3600, role="portfolio_and_open_picks", enable_search=search_grounding
            )
            llm_calls += 1
            secs = _split_marker_sections(_strip_code_fence(combo_out), ("PORTFOLIO_ACTION_PLAN", "OPEN_PICKS_CHECK"))
            if secs.get("PORTFOLIO_ACTION_PLAN"):
                port_text = secs["PORTFOLIO_ACTION_PLAN"]
            if secs.get("OPEN_PICKS_CHECK"):
                open_check_text = secs["OPEN_PICKS_CHECK"]
                open_file.write_text(open_check_text + "\n", encoding="utf-8")
                ids = ",".join(str(p["id"]) for p in open_picks if p.get("id") is not None)
                if ids:
                    runner(["mark-picks-checked", "--ids", ids, "--date", date_str], check=False)
        except Exception as exc:
            llm_errors.append(f"portfolio_and_open_picks: {exc}")
    else:
        if open_picks and llm is not None:
            try:
                op_txt = _call_llm(
                    _spec("open-picks-checker.md") + "\n\n" + rules_text,
                    "Check these open picks for material breaking news (use `recent_news` when provided) and return "
                    "only the Markdown bullets.\n\n# open picks JSON\n```json\n"
                    + dump_compact_json({"run_date": date_str, "open_picks": _open_picks_for_llm()}) + "\n```",
                    max_tokens=1500,
                    role="open_picks",
                    enable_search=search_grounding,
                )
                llm_calls += 1
                if op_txt and op_txt.strip():
                    open_check_text = _strip_code_fence(op_txt)
                    open_file.write_text(open_check_text + "\n", encoding="utf-8")
                    ids = ",".join(str(p["id"]) for p in open_picks if p.get("id") is not None)
                    if ids:
                        runner(["mark-picks-checked", "--ids", ids, "--date", date_str], check=False)
            except Exception as exc:
                llm_errors.append(f"open_picks: {exc}")

        if port_brief_in is not None and llm is not None:
            try:
                ai_port = _call_llm(
                    _spec("portfolio-analyst.md") + "\n\n" + rules_text,
                    "Return the Markdown body for `## Portfolio Action Plan` (no `#`, `##`, or `###` headings).\n\n```json\n"
                    + dump_compact_json(port_brief_in) + "\n```",
                    max_tokens=3000,
                    role="portfolio",
                )
                llm_calls += 1
                if ai_port and ai_port.strip():
                    port_text = _strip_code_fence(ai_port)
            except Exception as exc:
                llm_errors.append(f"portfolio: {exc}")

    if not written:
        report_path.write_text(
            _plain_page(date_str, "No stocks passed today's screen, so there are no new research ideas today.",
                        payload, port_text, assessment_text, reminders_text, open_check_text),
            encoding="utf-8",
        )
        runner(["validate-report", "--report", report_path, "--candidates", candidates_path], check=False)
        runner(["export-tos", "--report", report_path, "--candidates", candidates_path, *port_args, "--output-dir", r_dir], check=False)
        runner(["render-html", "--report", report_path, "--candidates", candidates_path, *port_args], check=False)
        runner(["notify", "--report", report_path, *port_args, *dry_args], check=False)
        usage_summary = llm.usage_summary() if isinstance(llm, CloudLlmClient) else {
            "calls": llm_calls, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
            "thought_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "by_role": {},
        }
        return {
            "ok": True, "outcome": "screen_empty", "cards": 0, "llm_calls": llm_calls,
            "cost_usd": usage_summary["cost_usd"], "token_usage": usage_summary,
            "materialized": materialized, "report_path": str(report_path),
        }

    if llm is None:
        # Deterministic fallback when no LLM API key is provided in GitHub Secrets
        from src.cli import _render_sample_report

        critic_skipped = True
        report_path.write_text(_render_sample_report(payload), encoding="utf-8")
        portfolio_file = work_dir / "portfolio_action_plan.md"
        if port_text:
            portfolio_file.write_text(port_text, encoding="utf-8")
        rep_args: list[Any] = ["repair-report", "--report", report_path, "--candidates", candidates_path]
        if open_check_text:
            rep_args += ["--open-picks-file", open_file]
        if port_text:
            rep_args += ["--portfolio-file", portfolio_file]
        if assessment_text:
            rep_args += ["--assessment-file", assessment_file]
        if reminders_text:
            rep_args += ["--reminders-file", reminders_file]
        runner(rep_args, check=False)
        _, v_out, _ = runner(["validate-report", "--report", report_path, "--candidates", candidates_path], check=False)
        v_res = _json_tail(v_out) or {"ok": False, "cards_checked": 0}
        cards = int(v_res.get("cards_checked") or 0)
    else:
        # ---- Stage 2: AI Analyst Passes (batched by spec group to stay within free-tier RPD, or 1-per-ticker) ----
        if use_batch:
            good = []
            failed = []
            b12 = [c for c in written if int(c["bucket"]) in (1, 2)]
            b34 = [c for c in written if int(c["bucket"]) in (3, 4)]

            def _run_analyst_batch(batch_cands: list[dict[str, Any]], group_label: str) -> None:
                nonlocal llm_calls
                if not batch_cands:
                    return
                buckets_present = sorted({int(c["bucket"]) for c in batch_cands})
                if group_label == "b12":
                    sys_prompt = _spec("catalyst-swing-analyst.md") + "\n\n" + rules_text
                elif buckets_present == [3]:
                    sys_prompt = _spec("forensic-fundamental-analyst.md") + "\n\n" + rules_text
                elif buckets_present == [4]:
                    sys_prompt = _spec("etf-macro-analyst.md") + "\n\n" + rules_text
                else:
                    sys_prompt = (
                        _spec("forensic-fundamental-analyst.md")
                        + "\n\n---\n\n"
                        + _spec("etf-macro-analyst.md")
                        + "\n\n---\n\n"
                        + rules_text
                    )
                grouped_buckets: dict[str, list[dict[str, Any]]] = {}
                for c in batch_cands:
                    grouped_buckets.setdefault(f"bucket_{int(c['bucket'])}", []).append(_cand_for_llm(c))
                batch_payload = {
                    "run_date": payload.get("run_date"),
                    "macro": payload.get("macro"),
                    "buckets": grouped_buckets,
                }
                ticker_list = ", ".join(f"{c['ticker']} ({c['direction']} B{c['bucket']})" for c in batch_cands)
                user_p = (
                    f"Research EVERY candidate in this batch ({len(batch_cands)} total): {ticker_list}.\n"
                    "Use `recent_news` when provided for live catalyst context. Do NOT write Ref Price, Entry Zone, "
                    "or How to Lay This Trade lines (Python inserts them).\n"
                    "Output each candidate strictly separated by an exact header line:\n"
                    "=== TICKER: <SYMBOL> ===\n"
                    "followed by `#### Evidence — <SYMBOL>` and either the draft card (`### [LONG/SHORT] <SYMBOL> ...`) "
                    "or `DROPPED: <SYMBOL> — reason`.\n\n"
                    "# candidates JSON\n```json\n" + dump_compact_json(batch_payload) + "\n```"
                )
                try:
                    raw_out = _call_llm(
                        sys_prompt,
                        user_p,
                        max_tokens=min(7500, 1400 * len(batch_cands) + 600),
                        role=f"analyst_batch_{group_label}",
                        enable_search=search_grounding,
                    )
                    llm_calls += 1
                    parsed = _split_ticker_sections(raw_out, [str(c["ticker"]) for c in batch_cands])
                    for c in batch_cands:
                        sym = str(c["ticker"]).upper()
                        txt = parsed.get(sym, "").strip()
                        if txt:
                            good.append((c, txt))
                        else:
                            failed.append(c)
                except Exception as exc:
                    llm_errors.append(f"analyst_batch({group_label}): {exc}")
                    failed.extend(batch_cands)

            _run_analyst_batch(b12, "b12")
            _run_analyst_batch(b34, "b34")
        else:
            def _run_analyst(c: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
                b = int(c["bucket"])
                spec_name = "etf-macro-analyst.md" if b == 4 else ("forensic-fundamental-analyst.md" if b == 3 else "catalyst-swing-analyst.md")
                hz = c.get("horizon") or HORIZON[b]
                one = {
                    "run_date": payload.get("run_date"),
                    "macro": payload.get("macro"),
                    "buckets": {f"bucket_{b}": [_cand_for_llm(c)]},
                }
                user_p = (
                    f"Research ONE candidate: {c['ticker']} ({c['direction']}, Bucket {b}, {hz}).\n"
                    "Return your `#### Evidence — TICKER` section followed by the card (or `DROPPED: TICKER — reason`).\n\n"
                    "# candidates JSON\n```json\n" + dump_compact_json(one) + "\n```"
                )
                try:
                    txt = _call_llm(
                        _spec(spec_name) + "\n\n" + rules_text,
                        user_p,
                        max_tokens=2000,
                        role="analyst",
                        ticker=str(c["ticker"]),
                        enable_search=search_grounding,
                    )
                    return c, bool(txt and txt.strip()), _strip_code_fence(txt)
                except Exception as exc:
                    llm_errors.append(f"analyst({c['ticker']}): {exc}")
                    return c, False, ""

            # Group Stage 2 passes by agent spec so consecutive calls reuse the same system prompt prefix for caching.
            def _spec_group(c: dict[str, Any]) -> int:
                b = int(c["bucket"])
                return 2 if b == 4 else (1 if b == 3 else 0)

            analyst_batch = sorted(written, key=lambda c: (_spec_group(c), -float(c.get("score") or 0.0)))
            effective_workers = min(max(1, int(max_workers)), 2) if provider == "gemini" else max(1, int(max_workers))
            with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as ex:
                outs = list(ex.map(_run_analyst, analyst_batch))
            llm_calls += len(written)
            good = [(c, t) for c, ok, t in outs if ok]
            failed = [c for c, ok, _ in outs if not ok]

        # ---- Stage 2.5: Structured Bull/Bear Debate ----
        debate_targets = [(c, t) for c, t in good if "### [" in t]
        debate_spec = _spec("devil-advocate-debater.md") + "\n\n" + rules_text
        debate_by_id: dict[int, str] = {}
        if debate_targets:
            if use_batch:
                chunks: list[str] = []
                for c, atext in debate_targets:
                    side_role = "Bear Prosecutor" if str(c.get("direction", "")).upper() == "LONG" else "Bull Defender"
                    chunks.append(
                        f"## {c['ticker']} ({c['direction']}, Bucket {c['bucket']}) — Role: {side_role}\n"
                        f"{atext}\n"
                        f"```json\n{dump_compact_json(_cand_for_llm(c))}\n```"
                    )
                batch_debate_prompt = (
                    f"Run the adversarial debate for ALL {len(debate_targets)} surviving draft cards below.\n"
                    "Separate each ticker cleanly with an exact header line:\n"
                    "=== TICKER: <SYMBOL> ===\n"
                    "followed by `#### Adversarial Debate — <SYMBOL> (Bear Prosecutor / Bull Defender)`.\n\n"
                    + "\n\n".join(chunks)
                )
                try:
                    raw_deb = _call_llm(
                        debate_spec,
                        batch_debate_prompt,
                        max_tokens=min(6000, 800 * len(debate_targets) + 400),
                        role="debater_batch",
                        enable_search=search_grounding,
                    )
                    llm_calls += 1
                    parsed_deb = _split_ticker_sections(raw_deb, [str(c["ticker"]) for c, _ in debate_targets])
                    for c, _ in debate_targets:
                        dtxt = parsed_deb.get(str(c["ticker"]).upper(), "").strip()
                        if dtxt:
                            debate_by_id[id(c)] = dtxt
                except Exception as exc:
                    llm_errors.append(f"debater_batch: {exc}")
            else:
                def _run_debater(pair: tuple[dict[str, Any], str]) -> tuple[int, str]:
                    c, atext = pair
                    side_role = "Bear Prosecutor" if str(c.get("direction", "")).upper() == "LONG" else "Bull Defender"
                    b = int(c["bucket"])
                    one = {
                        "run_date": payload.get("run_date"),
                        "macro": payload.get("macro"),
                        "buckets": {f"bucket_{b}": [_cand_for_llm(c)]},
                    }
                    up = (
                        f"Act as the {side_role} against the analyst draft for {c['ticker']} ({c['direction']}, Bucket {b}).\n\n"
                        "# Analyst Draft\n" + atext + "\n\n# Candidate JSON\n```json\n" + dump_compact_json(one) + "\n```"
                    )
                    try:
                        return id(c), _strip_code_fence(
                            _call_llm(
                                debate_spec, up, max_tokens=900, role="debater", ticker=str(c["ticker"]),
                                enable_search=search_grounding,
                            )
                        )
                    except Exception as exc:
                        llm_errors.append(f"debater({c['ticker']}): {exc}")
                        return id(c), ""

                effective_workers = min(max(1, int(max_workers)), 2) if provider == "gemini" else max(1, int(max_workers))
                with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as ex:
                    for cid, dtxt in ex.map(_run_debater, debate_targets):
                        if dtxt:
                            debate_by_id[cid] = dtxt
                llm_calls += len(debate_targets)

        # ---- Stage 3: Adversarial Risk Critic (surviving draft cards only) ----
        draft_good = [(c, t) for c, t in good if "### [" in t]
        dropped_by_analyst: list[str] = []
        for c, t in good:
            if "### [" not in t:
                dm = re.search(r"^DROPPED:\s*(.+)$", t, re.MULTILINE)
                reason = dm.group(1).strip() if dm else "no draft card produced"
                dropped_by_analyst.append(f"{c['ticker']} (Bucket {c['bucket']}): dropped by analyst ({reason}).")

        portfolio_file = work_dir / "portfolio_action_plan.md"
        if port_text:
            portfolio_file.write_text(port_text, encoding="utf-8")
        rejected_lines = (
            dropped_by_analyst
            + [f"{c['ticker']} (Bucket {c['bucket']}): analyst pass failed." for c in failed]
            + [f"{c['ticker']} (Bucket {c['bucket']}): over daily write-up cap." for c in over]
        )

        def _repair_val() -> tuple[bool, dict[str, Any]]:
            rep_args: list[Any] = ["repair-report", "--report", report_path, "--candidates", candidates_path]
            for ln in rejected_lines:
                rep_args += ["--rejected", ln]
            if open_check_text:
                rep_args += ["--open-picks-file", open_file]
            if port_text:
                rep_args += ["--portfolio-file", portfolio_file]
            if assessment_text:
                rep_args += ["--assessment-file", assessment_file]
            if reminders_text:
                rep_args += ["--reminders-file", reminders_file]
            runner(rep_args, check=False)
            rc_v, v_out, _ = runner(["validate-report", "--report", report_path, "--candidates", candidates_path], check=False)
            return rc_v == 0, (_json_tail(v_out) or {"ok": False, "cards_checked": 0, "errors": ["validator failed"]})

        ok_val, v_res = False, {}
        if not draft_good:
            # Skip Stage 3 LLM call completely when every candidate was already dropped or failed in Stage 2.
            report_path.write_text(
                _plain_page(
                    date_str,
                    "Every screened candidate was filtered out during Stage 2 review, so there are no new setups today.",
                    payload, port_text, assessment_text, reminders_text, open_check_text,
                ),
                encoding="utf-8",
            )
            if failed and not dropped_by_analyst:
                critic_skipped = True
            ok_val, v_res = _repair_val()
        else:
            parts = ["# Analyst write-ups and Stage 2.5 Adversarial Debates (surviving draft cards only)\n"]
            for c, t in draft_good:
                b_i = int(c["bucket"])
                who = "ETF & Multi-Asset Analyst" if b_i == 4 else ("Forensic Fundamental Analyst" if b_i == 3 else "Catalyst & Swing Analyst")
                dtxt = debate_by_id.get(id(c), "")
                parts.append(f"\n## {c['ticker']} ({c['direction']}, Bucket {c['bucket']}) — {who}\n{t}\n" + (f"\n{dtxt}\n" if dtxt else ""))
            writeups = "".join(parts)

            critic_view = compact_critic_payload(payload, {id(c) for c, _ in draft_good})
            critic_sys = _spec("risk-critic.md") + "\n\n" + rules_text
            critic_user = (
                f"Write the complete daily research brief for {date_str} in the exact Markdown format required. "
                "Output ONLY the Markdown brief (no preamble or code fences). Do not write Ref Price, Entry Zone, "
                "or How to Lay This Trade lines; the program inserts them deterministically.\n\n# Candidates JSON\n```json\n"
                + dump_compact_json(critic_view) + "\n```\n\n" + writeups
            )
            try:
                draft = _strip_code_fence(_call_llm(critic_sys, critic_user, max_tokens=6000, role="critic"))
                llm_calls += 1
                report_path.write_text(draft + "\n", encoding="utf-8")
                ok_val, v_res = _repair_val()
                if not ok_val:
                    errs = "\n".join(f"- {e}" for e in v_res.get("errors", []))
                    fixed = _strip_code_fence(
                        _call_llm(
                            critic_sys,
                            f"Fix these validator errors and return ONLY the corrected full Markdown brief:\n{errs}\n\n{draft}",
                            max_tokens=6000,
                            role="critic_fix",
                        )
                    )
                    llm_calls += 1
                    report_path.write_text(fixed + "\n", encoding="utf-8")
                    ok_val, v_res = _repair_val()
                if not ok_val:
                    validator_errors = [str(e) for e in (v_res.get("errors") or [])[:10]]
            except Exception as exc:
                llm_errors.append(f"critic: {exc}")
                ok_val = False

            if not ok_val:
                critic_skipped = True
                report_path.write_text(
                    _plain_page(date_str, "Cloud critic step did not validate cleanly; showing portfolio and regime summary.",
                                payload, port_text, assessment_text, reminders_text, open_check_text),
                    encoding="utf-8",
                )
                ok_val, v_res = _repair_val()

        cards = int(v_res.get("cards_checked") or 0)

    if cards:
        runner(["record-ledger", "--report", report_path, "--candidates", candidates_path, "--date", date_str, "--model-id", model_label], check=False)

    usage_summary = llm.usage_summary() if isinstance(llm, CloudLlmClient) else {
        "calls": llm_calls, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
        "thought_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "by_role": {},
    }
    if isinstance(llm, CloudLlmClient) and llm.usage_records:
        calls_path = d_dir / "llm_calls.jsonl"
        with calls_path.open("a", encoding="utf-8") as fh:
            for rec in llm.usage_records:
                fh.write(json.dumps({"run_date": date_str, "kind": "scheduled", **rec}) + "\n")

    runner(["export-tos", "--report", report_path, "--candidates", candidates_path, *port_args, "--output-dir", r_dir], check=False)
    banner_args = ["--banner", "Cloud runner used fallback mode today (no AI critic review)."] if critic_skipped else []
    runner(["render-html", "--report", report_path, "--candidates", candidates_path, *port_args, *banner_args], check=False)
    runner(["mark-closes-reported", "--candidates", candidates_path, "--date", date_str], check=False)
    log_args: list[Any] = [
        "log-run", "--date", date_str, "--outcome", "brief" if cards else "all_rejected",
        "--runner", "cloud-runner",
        "--model-id", getattr(llm, "active_model", None) or model_label,
        "--universe", stats.get("universe_scanned") or 0,
        "--with-bars", stats.get("pass1_ohlcv_loaded") or 0, "--candidates-count", len(cands),
        "--cards", cards, "--calls", llm_calls,
        "--cost-usd", usage_summary["cost_usd"],
        "--input-tokens", usage_summary["input_tokens"],
        "--output-tokens", usage_summary["output_tokens"],
        "--cached-tokens", usage_summary["cached_tokens"],
        *(["--critic-skipped"] if critic_skipped else []),
        *(["--grade-failed"] if grade_failed else []),
    ]
    runner(log_args, check=False)
    _, n_out, _ = runner(["notify", "--report", report_path, *port_args, *dry_args], check=False)

    return {
        "ok": True,
        "run_date": date_str,
        "outcome": "brief" if cards else "all_rejected",
        "cards": cards,
        "llm_provider": provider,
        "llm_model": getattr(llm, "active_model", None) or model_id,
        "llm_calls": llm_calls,
        "batch_mode": use_batch,
        "news_grounded_tickers": len(news_by_ticker),
        "cost_usd": usage_summary["cost_usd"],
        "token_usage": usage_summary,
        "critic_skipped": critic_skipped,
        "llm_errors": llm_errors[:8],
        "validator_errors": validator_errors[:8],
        "materialized": materialized,
        "report_path": str(report_path),
        "notify": _json_tail(n_out),
    }
