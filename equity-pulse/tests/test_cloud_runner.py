"""Hermetic tests for the GitHub Actions cloud travel runner and Discord file-attachment delivery."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import yaml

from src.cloud_runner import (
    CloudLlmClient,
    detect_llm_provider,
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

