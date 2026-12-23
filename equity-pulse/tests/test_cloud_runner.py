"""Hermetic tests for the GitHub Actions cloud travel runner and Discord file-attachment delivery."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import yaml

from src.cloud_runner import (
    CloudLlmClient,
    compact_candidate_for_llm,
    compact_critic_payload,
    compact_portfolio_for_llm,
    detect_fallback_llm_config,
    detect_llm_provider,
    dump_compact_json,
    estimate_llm_cost_usd,
    is_quota_exhausted_error,
    materialize_cloud_data_files,
    run_cloud_daily,
)
from src.notify.push import _dispatch_channels, _split_discord_chunks, send_notifications


def test_materialize_cloud_data_files_decodes_b64_safely(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("EP_POSITIONS_CSV_B64", base64.b64encode(b"Symbol,Qty\nNVDA,100\n").decode("ascii"))
    monkeypatch.setenv("EP_SCHWAB_TOKENS_B64", base64.b64encode(b'{"refresh_token":"R"}').decode("ascii"))
    monkeypatch.delenv("EP_ORDERS_CSV_B64", raising=False)
    monkeypatch.delenv("EP_REMINDERS_JSON_B64", raising=False)

    res = materialize_cloud_data_files(tmp_path)
    assert res["positions.csv"] is True and res["schwab_tokens.json"] is True
    assert res["orders.csv"] is False and res["reminders.json"] is False
    assert "NVDA,100" in (tmp_path / "positions.csv").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "schwab_tokens.json").read_text(encoding="utf-8"))["refresh_token"] == "R"


def test_detect_llm_provider_and_rest_clients(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "G_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "A_KEY")
    monkeypatch.delenv("EP_CLOUD_LLM_PROVIDER", raising=False)
    prov, key, _ = detect_llm_provider()
    assert prov == "gemini" and key == "G_KEY"

    monkeypatch.setenv("EP_CLOUD_LLM_PROVIDER", "anthropic")
    prov2, key2, _ = detect_llm_provider()
    assert prov2 == "anthropic" and key2 == "A_KEY"

    class _Resp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Sess:
        def post(self, url, **kw):
            if "generativelanguage" in url:
                return _Resp({"candidates": [{"content": {"parts": [{"text": "gemini ok"}]}}]})
            return _Resp({"content": [{"type": "text", "text": "claude ok"}]})

    assert CloudLlmClient("gemini", "K", "gemini-2.5-pro", session=_Sess()).generate("sys", "usr") == "gemini ok"
    assert CloudLlmClient("anthropic", "K", "claude-sonnet-4-20250514", session=_Sess()).generate("sys", "usr") == "claude ok"


def test_gemini_client_header_auth_thought_filtering_and_fallback() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _FallbackSess:
        def post(self, url: str, **kw: Any) -> _Resp:
            calls.append((url, kw))
            assert "key=" not in url and not kw.get("params")
            assert kw["headers"]["x-goog-api-key"] == "MY_SECRET_KEY"
            if "bad-model" in url:
                return _Resp(404, {"error": {"message": "models/bad-model is not found"}})
            return _Resp(
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "internal thought", "thought": True},
                                    {"text": "final brief"},
                                ]
                            }
                        }
                    ]
                },
            )

    client = CloudLlmClient("gemini", "MY_SECRET_KEY", "models/bad-model", session=_FallbackSess(), retry_sleep=lambda _s: None)
    out = client.generate("sys", "usr", max_tokens=900)
    assert out == "final brief"
    assert client.active_model == "gemini-3.5-flash"
    assert len(calls) == 2
    assert "models/models/" not in calls[0][0]


def test_gemini_client_discovers_live_models_when_static_models_return_404() -> None:
    class _Resp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _DiscoverSess:
        def get(self, url: str, **kw: Any) -> _Resp:
            assert url.endswith("/v1beta/models")
            return _Resp(
                200,
                {
                    "models": [
                        {"name": "models/gemini-4-helium", "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/gemini-3.9-flash-image", "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
                    ]
                },
            )

        def post(self, url: str, **kw: Any) -> _Resp:
            if "gemini-3.8-flash" in url:
                return _Resp(200, {"candidates": [{"content": {"parts": [{"text": "discovered ok"}]}}]})
            return _Resp(404, {"error": {"message": "retired"}})

    client = CloudLlmClient("gemini", "K", "old-model", session=_DiscoverSess(), retry_sleep=lambda _s: None)
    assert client.generate("sys", "usr") == "discovered ok"
    assert client.active_model == "gemini-3.8-flash"


def test_discord_chunking_and_multipart_attachments(tmp_path: Path, monkeypatch) -> None:
    long_text = "\n".join(f"Line {i}: " + ("x" * 80) for i in range(40))
    chunks = _split_discord_chunks(long_text, limit=500)
    assert len(chunks) > 1 and all(len(c) <= 500 for c in chunks)

    rep = tmp_path / "2026-12-22.md"
    html_p = tmp_path / "2026-12-22.html"
    rep.write_text("# Equity Pulse Daily Research Brief — 2026-12-22\n\nNo setups passed review today.\n", encoding="utf-8")
    html_p.write_text("<!DOCTYPE html><html><body>ok</body></html>", encoding="utf-8")

    posted: list[dict[str, Any]] = []

    class _Resp:
        def raise_for_status(self) -> None:
            return None

    def _fake_post(url, **kw):
        posted.append({"url": url, "has_files": "files" in kw, "file_keys": sorted((kw.get("files") or {}).keys())})
        return _Resp()

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/secret")
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setattr("src.notify.push.requests.post", _fake_post)

    out = send_notifications(rep, dry_run=False)
    assert out["sent"] == ["discord"]
    assert len(posted) == 1 and posted[0]["has_files"] is True
    assert posted[0]["file_keys"] == ["files[0]", "files[1]"]

    # Dry run lists attachment filenames cleanly
    dry = _dispatch_channels("hello", email_subject="sub", email_body="body", dry_run=True, attachments=[rep, html_p])
    assert dry["attachments"] == ["2026-12-22.md", "2026-12-22.html"]


def test_run_cloud_daily_full_ai_stages_hermetic(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    data_dir.mkdir()
    rep_dir.mkdir()
    cand_path = data_dir / "candidates_2026-12-22.json"
    cand_path.write_text(
        json.dumps(
            {
                "run_date": "2026-12-22",
                "macro": {"choppy_regime": False},
                "buckets": {
                    "bucket_1": [
                        {
                            "ticker": "ACME", "direction": "LONG", "bucket": 1, "horizon": "1-5d", "score": 85.0,
                            "ref_price": 50.0, "entry_low": 49.5, "entry_high": 50.5, "stop_price": 46.0, "target_price": 60.0,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    calls_seen: list[str] = []

    def _fake_cli(args, check=True):
        cmd = str(args[0])
        calls_seen.append(cmd)
        if cmd == "ingest":
            return 0, json.dumps({"universe_scanned": 10, "pass1_ohlcv_loaded": 10}), ""
        if cmd == "validate-report":
            return 0, json.dumps({"ok": True, "cards_checked": 0, "errors": []}), ""
        if cmd == "notify":
            return 0, json.dumps({"dry_run": True, "sent": []}), ""
        return 0, "{}", ""

    class _FakeLlm:
        def __init__(self) -> None:
            self.n = 0

        def generate(self, sys_p: str, usr_p: str, max_tokens: int = 2000) -> str:
            self.n += 1
            if "Adversarial Bull/Bear Debater" in sys_p:
                return "#### Adversarial Debate — ACME (Bear Prosecutor)\n- **Debate Verdict**: MODERATE_CONCERN\n"
            if "Risk Critic" in sys_p:
                return "# Equity Pulse Daily Research Brief — 2026-12-22\n\n## Plain-English Summary\nTest.\n\nNo setups passed review today.\n"
            return "#### Evidence — ACME\n### [LONG] ACME — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: Test.\n"

    llm = _FakeLlm()
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    res = run_cloud_daily(
        run_date="2026-12-22",
        dry_run_notify=True,
        data_dir=data_dir,
        reports_dir=rep_dir,
        llm_client=llm,
        cli_runner=_fake_cli,
    )
    assert res["ok"] is True
    # Analyst (1) + Stage 2.5 Debater (1) + Stage 3 Risk Critic (1) = 3 LLM calls
    assert llm.n == 3 and res["llm_calls"] == 3
    for required_step in ("grade-ledger", "ingest", "screen", "enrich", "portfolio-guard", "export-tos", "render-html", "notify"):
        assert required_step in calls_seen


def test_github_actions_workflows_valid_and_least_privilege() -> None:
    root = Path(__file__).resolve().parents[2]
    for fname in ("equity-pulse-daily.yml", "equity-pulse-intraday.yml"):
        wf_path = root / ".github" / "workflows" / fname
        assert wf_path.exists(), fname
        doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        assert doc["permissions"] == {"contents": "read", "issues": "write"}
        assert "schedule" in doc[True] or "schedule" in doc.get("on", {})

    reauth_wf = root / ".github" / "workflows" / "schwab-remote-reauth.yml"
    assert reauth_wf.exists()
    rdoc = yaml.safe_load(reauth_wf.read_text(encoding="utf-8"))
    assert rdoc["permissions"] == {"contents": "read", "issues": "write"}
    triggers = rdoc.get(True) or rdoc.get("on") or {}
    assert "issue_comment" in triggers
    job_if = str((rdoc.get("jobs") or {}).get("exchange-and-save", {}).get("if") or "")
    assert "github.repository_owner" in job_if
    assert "[schwab-reauth]" in job_if

    ci_wf = root / ".github" / "workflows" / "ci-tests.yml"
    assert ci_wf.exists()
    cidoc = yaml.safe_load(ci_wf.read_text(encoding="utf-8"))
    assert cidoc["permissions"] == {"contents": "read"}
    ci_steps = (cidoc.get("jobs") or {}).get("pytest", {}).get("steps") or []
    assert any("pytest" in str(s.get("run") or "") for s in ci_steps)

    # Verify DST guard, llm_calls.jsonl cache, and failure Discord alert exist on daily/intraday workflows
    daily_txt = (root / ".github" / "workflows" / "equity-pulse-daily.yml").read_text(encoding="utf-8")
    assert "America/New_York" in daily_txt and "llm_calls.jsonl" in daily_txt and "if: failure()" in daily_txt
    intraday_txt = (root / ".github" / "workflows" / "equity-pulse-intraday.yml").read_text(encoding="utf-8")
    assert "America/New_York" in intraday_txt and "if: failure()" in intraday_txt


def test_fred_error_notes_redact_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """FRED network exceptions often embed api_key=... in str(exc); notes must log only type(exc).__name__."""
    import datetime as dt
    from src.ingest import macro_earnings

    secret = "super-secret-fred-key-12345"
    monkeypatch.setenv("FRED_API_KEY", secret)
    monkeypatch.setattr(macro_earnings, "load_env", lambda: None)

    def _boom(series_id: str, api_key: str, timeout: float = 10.0) -> float | None:
        raise ConnectionError(f"GET https://api.stlouisfed.org/fred?series_id={series_id}&api_key={api_key}")

    monkeypatch.setattr(macro_earnings, "_fetch_fred_latest", _boom)
    ctx = macro_earnings.fetch_macro_context(dt.date(2026, 12, 22), vix_fetcher=lambda: (None, None))
    joined = " | ".join(ctx.notes)
    assert secret not in joined
    assert "api_key=" not in joined
    assert "FRED VIXCLS unavailable: ConnectionError" in joined
    assert "FRED DGS10 unavailable: ConnectionError" in joined


def test_estimate_llm_cost_and_client_usage_tracking() -> None:
    # Gemini Flash: 100k input (20k cached -> 80k uncached), 10k output + 5k thoughts
    g_cost = estimate_llm_cost_usd(
        "gemini", "gemini-3.5-flash",
        input_tokens=100_000, output_tokens=10_000, cached_tokens=20_000, thought_tokens=5_000,
    )
    expected_g = round((80_000 * 0.30 + 20_000 * 0.30 * 0.25 + 15_000 * 2.50) / 1_000_000.0, 6)
    assert g_cost == expected_g

    # Anthropic Sonnet: 50k total input (10k uncached + 10k cache write + 30k cache read), 5k output
    a_cost = estimate_llm_cost_usd(
        "anthropic", "claude-sonnet-4-20250514",
        input_tokens=50_000, output_tokens=5_000, cached_tokens=30_000, cache_creation_tokens=10_000,
    )
    expected_a = round((10_000 * 3.0 + 10_000 * 3.75 + 30_000 * 0.30 + 5_000 * 15.0) / 1_000_000.0, 6)
    assert a_cost == expected_a

    class _Resp:
        def __init__(self, body: dict[str, Any]) -> None:
            self.status_code = 200
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _UsageSess:
        def post(self, url: str, **kw: Any) -> _Resp:
            if "generativelanguage" in url:
                return _Resp({
                    "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 12_000,
                        "candidatesTokenCount": 1_500,
                        "cachedContentTokenCount": 4_000,
                        "thoughtsTokenCount": 500,
                        "totalTokenCount": 14_000,
                    },
                })
            return _Resp({
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 2_000,
                    "cache_creation_input_tokens": 1_000,
                    "cache_read_input_tokens": 5_000,
                    "output_tokens": 800,
                },
            })

    g_cli = CloudLlmClient("gemini", "K", "gemini-3.5-flash", session=_UsageSess())
    g_cli.generate("sys", "usr", role="analyst", ticker="ACME")
    g_cli.generate("sys", "usr", role="critic")
    gs = g_cli.usage_summary()
    assert gs["calls"] == 2
    assert gs["input_tokens"] == 24_000
    assert gs["output_tokens"] == 3_000
    assert gs["cached_tokens"] == 8_000
    assert gs["thought_tokens"] == 1_000
    assert gs["cost_usd"] > 0.0
    assert set(gs["by_role"].keys()) == {"analyst", "critic"}

    a_cli = CloudLlmClient("anthropic", "K", "claude-sonnet-4-20250514", session=_UsageSess())
    a_cli.generate("sys", "usr", role="critic")
    asum = a_cli.usage_summary()
    assert asum["input_tokens"] == 8_000
    assert asum["cached_tokens"] == 5_000
    assert asum["output_tokens"] == 800
    assert asum["cost_usd"] > 0.0


def test_compact_llm_payload_strips_chain_quotes_and_minifies() -> None:
    cand_a = {
        "ticker": "ACME", "direction": "LONG", "bucket": 1, "score": 90.0,
        "options_flow": {
            "flow_bias": "bullish", "iv_skew": 0.04, "gex": {"call_wall": 55.0},
            "top_unusual_contracts": [{"strike": 55.0}],
            "chain_quotes": {"2027-01-15": {"CALL": [{"strike": 50.0, "bid": 2.1}]}},
        },
        "options_playbook": {"recommended_vehicle": "call_spread", "steps": ["step 1"]},
    }
    cand_b = {
        "ticker": "DROPME", "direction": "SHORT", "bucket": 2, "score": 40.0,
        "options_flow": {"chain_quotes": {"2027-01-15": {"PUT": [{"strike": 20.0}]}}},
    }
    payload = {
        "run_date": "2026-12-22",
        "macro": {"choppy_regime": False},
        "scorecard": {
            "buckets": {
                "bucket_1": {
                    "n_closed": 28, "n_beat": 12, "pct_beat": 42.9, "mean_excess": 0.01,
                    "short": {"n": 5, "mean": 0.04, "mean_market_rel": 0.05},
                    "current_setup": {"since": "2026-12-10", "since_text": "ok", "extra": 123},
                }
            }
        },
        "buckets": {"bucket_1": [cand_a], "bucket_2": [cand_b]},
    }

    trimmed_a = compact_candidate_for_llm(cand_a)
    assert "chain_quotes" not in trimmed_a["options_flow"]
    assert trimmed_a["options_flow"]["gex"] == {"call_wall": 55.0}
    assert trimmed_a["options_playbook"]["recommended_vehicle"] == "call_spread"
    # Original dict is never mutated
    assert "chain_quotes" in cand_a["options_flow"]

    critic_view = compact_critic_payload(payload, {id(cand_a)})
    assert len(critic_view["buckets"]["bucket_1"]) == 1
    assert len(critic_view["buckets"]["bucket_2"]) == 0
    assert "chain_quotes" not in critic_view["buckets"]["bucket_1"][0]["options_flow"]
    b1_sc = critic_view["scorecard"]["buckets"]["bucket_1"]
    assert "pct_beat" not in b1_sc and "n_beat" not in b1_sc and "mean_excess" not in b1_sc
    assert "mean" not in b1_sc["short"] and b1_sc["short"]["mean_market_rel"] == 0.05
    assert b1_sc["current_setup"] == {"since": "2026-12-10", "since_text": "ok"}

    compact_str = dump_compact_json(critic_view)
    assert "\n  " not in compact_str
    assert "chain_quotes" not in compact_str

    port_in = {
        "run_date": "2026-12-22",
        "portfolio": {
            "core_positions": [
                {"ticker": "NVDA", "options_flow": {"gex": {"call_wall": 150.0}, "chain_quotes": {"2027-01-15": {}}}}
            ]
        },
    }
    trimmed_port = compact_portfolio_for_llm(port_in)
    assert "chain_quotes" not in trimmed_port["portfolio"]["core_positions"][0]["options_flow"]
    assert "chain_quotes" in port_in["portfolio"]["core_positions"][0]["options_flow"]


def test_run_cloud_daily_logs_tokens_cost_and_compact_prompts(tmp_path: Path, monkeypatch) -> None:
    from src import cli

    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    data_dir.mkdir()
    rep_dir.mkdir()
    cand_path = data_dir / "candidates_2026-12-22.json"
    cand_path.write_text(
        json.dumps(
            {
                "run_date": "2026-12-22",
                "macro": {"choppy_regime": False},
                "buckets": {
                    "bucket_1": [
                        {
                            "ticker": "ACME", "direction": "LONG", "bucket": 1, "horizon": "1-5d", "score": 85.0,
                            "ref_price": 50.0, "entry_low": 49.5, "entry_high": 50.5, "stop_price": 46.0, "target_price": 60.0,
                            "options_flow": {
                                "flow_bias": "bullish",
                                "chain_quotes": {"2027-01-15": {"CALL": [{"strike": 50.0, "bid": 2.5}]}},
                            },
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    prompts_seen: list[str] = []

    class _Resp:
        def __init__(self, text: str) -> None:
            self.status_code = 200
            self._body = {
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {
                    "promptTokenCount": 5_000,
                    "candidatesTokenCount": 400,
                    "cachedContentTokenCount": 1_000,
                    "thoughtsTokenCount": 200,
                    "totalTokenCount": 5_600,
                },
            }

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Sess:
        def post(self, url: str, **kw: Any) -> _Resp:
            sys_txt = kw["json"]["system_instruction"]["parts"][0]["text"]
            usr_txt = kw["json"]["contents"][0]["parts"][0]["text"]
            prompts_seen.append(usr_txt)
            if "Adversarial Bull/Bear Debater" in sys_txt:
                return _Resp("#### Adversarial Debate — ACME (Bear Prosecutor)\n- **Debate Verdict**: MODERATE_CONCERN\n")
            if "Risk Critic" in sys_txt:
                return _Resp("# Equity Pulse Daily Research Brief — 2026-12-22\n\n## Plain-English Summary\nTest.\n\nNo setups passed review today.\n")
            return _Resp("#### Evidence — ACME\n### [LONG] ACME — Bucket 1 (1-5d)\n- **Plain-English Takeaway**: Test.\n")

    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")

    def _fake_cli(args: list[Any], check: bool = True) -> tuple[int, str, str]:
        cmd = str(args[0])
        if cmd == "ingest":
            return 0, json.dumps({"universe_scanned": 10, "pass1_ohlcv_loaded": 10}), ""
        if cmd == "validate-report":
            return 0, json.dumps({"ok": True, "cards_checked": 0, "errors": []}), ""
        if cmd == "notify":
            return 0, json.dumps({"dry_run": True, "sent": []}), ""
        if cmd == "log-run":
            parsed = cli.build_parser().parse_args([str(a) for a in args])
            cli.cmd_log_run(parsed)
            return 0, "{}", ""
        return 0, "{}", ""

    llm = CloudLlmClient("gemini", "TEST_KEY", "gemini-3.5-flash", session=_Sess(), retry_sleep=lambda _s: None)
    res = run_cloud_daily(
        run_date="2026-12-22",
        dry_run_notify=True,
        data_dir=data_dir,
        reports_dir=rep_dir,
        llm_client=llm,
        cli_runner=_fake_cli,
    )

    assert res["ok"] is True
    assert res["llm_calls"] == 3
    assert res["cost_usd"] > 0.0
    assert res["token_usage"]["input_tokens"] == 15_000
    assert res["token_usage"]["output_tokens"] == 1_200
    assert res["token_usage"]["cached_tokens"] == 3_000
    # Prompts never contain raw chain_quotes or pretty-printed JSON, while on-disk candidates JSON is untouched
    assert len(prompts_seen) == 3
    assert all("chain_quotes" not in p for p in prompts_seen)
    assert all('\n  "run_date"' not in p for p in prompts_seen)
    on_disk = json.loads(cand_path.read_text(encoding="utf-8"))
    assert "chain_quotes" in on_disk["buckets"]["bucket_1"][0]["options_flow"]

    # Per-call telemetry written to llm_calls.jsonl and aggregated into runs.jsonl
    call_rows = [json.loads(l) for l in (data_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(call_rows) == 3
    assert {r["role"] for r in call_rows} == {"analyst", "debater", "critic"}
    assert all(r["total_cost_usd"] > 0 for r in call_rows)

    run_rows = [json.loads(l) for l in (data_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(run_rows) == 1
    assert run_rows[0]["runner"] == "cloud-runner"
    assert run_rows[0]["cost_usd"] == res["cost_usd"]
    assert run_rows[0]["input_tokens"] == 15_000
    assert run_rows[0]["output_tokens"] == 1_200
    assert run_rows[0]["cached_tokens"] == 3_000


def test_gemini_search_grounding_fallback_and_anthropic_prompt_cache() -> None:
    seen_bodies: list[dict[str, Any]] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Sess:
        def post(self, url: str, **kw: Any) -> _Resp:
            seen_bodies.append(kw["json"])
            if "generativelanguage" in url:
                if "tools" in kw["json"]:
                    return _Resp(400, {"error": {"message": "google_search tool not supported"}})
                return _Resp(200, {"candidates": [{"content": {"parts": [{"text": "fallback ok"}]}}]})
            return _Resp(200, {"content": [{"type": "text", "text": "cached claude ok"}], "usage": {"input_tokens": 100, "output_tokens": 20}})

    g = CloudLlmClient("gemini", "K", "gemini-3.5-flash", session=_Sess(), retry_sleep=lambda _s: None)
    assert g.generate("sys", "usr", enable_search=True, role="analyst") == "fallback ok"
    assert seen_bodies[0].get("tools") == [{"google_search": {}}]
    assert "tools" not in seen_bodies[1]

    a = CloudLlmClient("anthropic", "K", "claude-sonnet-4-20250514", session=_Sess())
    assert a.generate("static spec", "usr", role="analyst") == "cached claude ok"
    assert seen_bodies[2]["system"] == [{"type": "text", "text": "static spec", "cache_control": {"type": "ephemeral"}}]


def test_run_cloud_daily_executes_open_picks_checker(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    data_dir.mkdir()
    rep_dir.mkdir()
    (data_dir / "candidates_2026-12-22.json").write_text(
        json.dumps({"run_date": "2026-12-22", "macro": {"choppy_regime": False}, "buckets": {"bucket_1": []}}),
        encoding="utf-8",
    )
    cli_calls: list[list[str]] = []

    def _fake_cli(args: list[Any], check: bool = True) -> tuple[int, str, str]:
        str_args = [str(a) for a in args]
        cli_calls.append(str_args)
        cmd = str_args[0]
        if cmd == "ingest":
            return 0, json.dumps({"universe_scanned": 10, "pass1_ohlcv_loaded": 10}), ""
        if cmd == "open-picks":
            return 0, json.dumps({"open_picks": [{"id": 42, "ticker": "NVDA", "direction": "LONG", "run_date": "2026-12-18"}]}), ""
        if cmd == "notify":
            return 0, json.dumps({"dry_run": True, "sent": []}), ""
        return 0, "{}", ""

    class _Resp:
        def __init__(self, text: str) -> None:
            self.status_code = 200
            self._body = {
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {"promptTokenCount": 1_000, "candidatesTokenCount": 100},
            }

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Sess:
        def __init__(self) -> None:
            self.tools_used: list[Any] = []

        def post(self, url: str, **kw: Any) -> _Resp:
            self.tools_used.append(kw["json"].get("tools"))
            return _Resp("- **NVDA (LONG, picked 2026-12-18)**: No thesis-breaking news today.")

    sess = _Sess()
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    llm = CloudLlmClient("gemini", "TEST_KEY", "gemini-3.5-flash", session=sess, retry_sleep=lambda _s: None)
    res = run_cloud_daily(
        run_date="2026-12-22",
        dry_run_notify=True,
        data_dir=data_dir,
        reports_dir=rep_dir,
        llm_client=llm,
        cli_runner=_fake_cli,
    )
    assert res["ok"] is True and res["outcome"] == "screen_empty" and res["llm_calls"] == 1
    assert sess.tools_used == [[{"google_search": {}}]]
    assert any(c[0] == "mark-picks-checked" and "--ids" in c and "42" in c for c in cli_calls)
    report_txt = (rep_dir / "2026-12-22.md").read_text(encoding="utf-8")
    assert "## Open Picks Check" in report_txt
    assert "No thesis-breaking news today." in report_txt


def test_digest_pruning_drops_steps_ohlc_empty_and_caps_form4() -> None:
    cand = {
        "ticker": "ACME", "direction": "LONG", "bucket": 1, "score": 88.0, "empty_note": "", "missing": None, "flag": False,
        "options_flow": {"flow_bias": "bullish", "chain_quotes": {"2027-01-15": {"CALL": [{"strike": 50.0}]}}},
        "options_playbook": {"available": True, "recommended_vehicle": "call_spread", "expiry": "2027-01-15", "steps": ["1. huge step", "2. another step"]},
        "metrics": {"close": 50.0, "rvol_20d": 2.4, "recent_ohlc": [{"d": f"2026-12-{i:02d}", "c": 50.0} for i in range(1, 21)]},
        "sec": {
            "insider_summary": {"discretionary_buys": 7},
            "form4_transactions": [
                {"name": f"Ins{i}", "is_discretionary": i < 7, "shares": 1000 * i} for i in range(12)
            ],
        },
    }
    trimmed = compact_candidate_for_llm(cand)
    assert "chain_quotes" not in trimmed["options_flow"]
    assert "steps" not in trimmed["options_playbook"]
    assert trimmed["options_playbook"]["recommended_vehicle"] == "call_spread"
    assert "recent_ohlc" not in trimmed["metrics"] and trimmed["metrics"]["close"] == 50.0
    assert len(trimmed["sec"]["form4_transactions"]) == 5
    assert all(t["is_discretionary"] for t in trimmed["sec"]["form4_transactions"])
    assert "empty_note" not in trimmed and "missing" not in trimmed and trimmed["flag"] is False
    # Original untouched
    assert len(cand["options_playbook"]["steps"]) == 2 and len(cand["metrics"]["recent_ohlc"]) == 20


def test_repair_report_injects_trade_blueprint_deterministically() -> None:
    from src.validate import repair_report

    payload = {
        "run_date": "2026-12-22",
        "macro": {"choppy_regime": False},
        "buckets": {
            "bucket_1": [
                {
                    "ticker": "ACME", "direction": "LONG", "bucket": 1, "horizon": "1-5d",
                    "ref_price": 50.0, "entry_low": 49.5, "entry_high": 50.5, "stop_price": 46.0, "target_price": 60.0,
                    "rvol_20d": 2.5, "market_cap": 1_000_000_000,
                    "options_playbook": {
                        "available": True,
                        "recommended_vehicle": "Vertical Call Spread (2027-01-15 $50/$55)",
                        "steps": ["1. Check spread liquidity.", "2. Use a Net Debit Limit order in Schwab."],
                    },
                }
            ]
        },
    }
    draft = (
        "# Equity Pulse Daily Research Brief — 2026-12-22\n\n"
        "## Investing Recommendations (Long)\n"
        "### [LONG] ACME — Bucket 1 (1-5d)\n"
        "- **Plain-English Takeaway**: Strong breakout.\n"
        "- **How to Lay This Trade (Call Options — Research Blueprint)**: Hallucinated strike $999\n"
        "  - 1. Wrong step\n"
        "- **How this fails (Invalidation)**: Break below stop.\n"
    )
    repaired, notes = repair_report(draft, payload)
    assert notes["dropped"] == []
    assert "Vertical Call Spread (2027-01-15 $50/$55)" in repaired
    assert "2. Use a Net Debit Limit order in Schwab." in repaired
    assert "Hallucinated strike $999" not in repaired
    assert repaired.index("How to Lay This Trade") < repaired.index("How this fails (Invalidation)")


def test_gemini_429_quota_circuit_breaker_and_open_weight_fallback(monkeypatch) -> None:
    assert is_quota_exhausted_error(429, "HTTP 429: You exceeded your current quota, please check your plan and billing details.") is True
    assert is_quota_exhausted_error(429, "Rate limit exceeded, retry after 10s") is False
    assert is_quota_exhausted_error(503, "Service unavailable") is False

    monkeypatch.setenv("GROQ_API_KEY", "GROQ_TEST_KEY")
    monkeypatch.delenv("EP_FALLBACK_LLM_URL", raising=False)
    fb = detect_fallback_llm_config()
    assert fb is not None and "groq.com" in fb["url"] and fb["api_key"] == "GROQ_TEST_KEY"

    sleeps: list[float] = []
    posts: list[str] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Sess:
        def post(self, url: str, **kw: Any) -> _Resp:
            posts.append(url)
            if "generativelanguage" in url:
                return _Resp(429, {"error": {"message": "You exceeded your current quota, please check your plan and billing details."}})
            return _Resp(
                200,
                {
                    "choices": [{"message": {"content": "open-weight fallback ok"}}],
                    "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500},
                },
            )

    client = CloudLlmClient(
        "gemini", "GEM_KEY", "gemini-3.5-flash",
        session=_Sess(), retry_sleep=sleeps.append, fallback_config=fb,
    )
    assert client.generate("sys", "usr1", role="analyst") == "open-weight fallback ok"
    assert client.quota_exhausted is True
    assert sleeps == []  # circuit breaker fired immediately with zero backoff sleep
    # Second call bypasses Gemini directly and hits fallback only
    assert client.generate("sys", "usr2", role="critic") == "open-weight fallback ok"
    assert sum(1 for u in posts if "generativelanguage" in u) == 1
    assert sum(1 for u in posts if "groq.com" in u) == 2
    assert client.usage_summary()["input_tokens"] == 2400
    assert client.usage_summary()["output_tokens"] == 600


def test_run_cloud_daily_skips_stage3_critic_when_all_analysts_drop(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    rep_dir = tmp_path / "reports"
    data_dir.mkdir()
    rep_dir.mkdir()
    (data_dir / "candidates_2026-12-22.json").write_text(
        json.dumps(
            {
                "run_date": "2026-12-22",
                "macro": {"choppy_regime": False},
                "buckets": {
                    "bucket_1": [
                        {
                            "ticker": "ACME", "direction": "LONG", "bucket": 1, "horizon": "1-5d", "score": 85.0,
                            "ref_price": 50.0, "entry_low": 49.5, "entry_high": 50.5, "stop_price": 46.0, "target_price": 60.0,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    repair_args_seen: list[list[str]] = []

    def _fake_cli(args: list[Any], check: bool = True) -> tuple[int, str, str]:
        str_args = [str(a) for a in args]
        cmd = str_args[0]
        if cmd == "ingest":
            return 0, json.dumps({"universe_scanned": 10, "pass1_ohlcv_loaded": 10}), ""
        if cmd == "repair-report":
            repair_args_seen.append(str_args)
            return 0, "{}", ""
        if cmd == "validate-report":
            return 0, json.dumps({"ok": True, "cards_checked": 0, "errors": []}), ""
        if cmd == "notify":
            return 0, json.dumps({"dry_run": True, "sent": []}), ""
        return 0, "{}", ""

    class _DropLlm:
        def __init__(self) -> None:
            self.n = 0

        def generate(self, sys_p: str, usr_p: str, max_tokens: int = 2000) -> str:
            self.n += 1
            return "#### Evidence — ACME\nDROPPED: ACME — no verified catalyst\n"

    llm = _DropLlm()
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    res = run_cloud_daily(
        run_date="2026-12-22",
        dry_run_notify=True,
        data_dir=data_dir,
        reports_dir=rep_dir,
        llm_client=llm,
        cli_runner=_fake_cli,
    )
    assert res["ok"] is True and res["outcome"] == "all_rejected"
    assert llm.n == 1 and res["llm_calls"] == 1  # Stage 3 Critic skipped completely
    assert any("dropped by analyst" in " ".join(a) for a in repair_args_seen)




