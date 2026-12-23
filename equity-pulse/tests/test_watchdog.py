"""Unit & security guardrail tests for the Equity Pulse Watchdog agent (`src/watchdog.py`)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.watchdog import (
    MAX_LLM_CALLS_PER_RUN,
    WatchdogBudgetExceeded,
    WatchdogFinding,
    _BudgetedLlm,
    attempt_safe_draft_pr,
    inspect_actions_runs,
    is_path_editable_by_watchdog,
    run_watchdog,
    sanitize_log_snippet,
    strip_personal_sections,
)


def test_protected_path_allowlist_blocks_all_sensitive_paths(tmp_path: Path) -> None:
    assert is_path_editable_by_watchdog("equity-pulse/src/cloud_runner.py") is True
    assert is_path_editable_by_watchdog("equity-pulse/src/ingest/sec_edgar.py") is True

    forbidden = [
        ".github/workflows/equity-pulse-daily.yml",
        ".agents/agents/risk-critic.md",
        "equity-pulse/.agents/AGENTS.md",
        "AGENTS.md",
        "CLAUDE.md",
        "scripts/audit_agent_security.py",
        "equity-pulse/src/ingest/schwab_client.py",
        "equity-pulse/src/watchdog.py",
        "equity-pulse/src/./watchdog.py",
        "equity-pulse/src//watchdog.py",
        "equity-pulse/src/Watchdog.py",
        "equity-pulse/src/ingest/Schwab_Client.py",
        "equity-pulse/src/state_sync.py",
        "equity-pulse/src/config.py",
        "equity-pulse/src/validate.py",
        "equity-pulse/tests/test_watchdog.py",
        "equity-pulse/data/positions.csv",
        "equity-pulse/.env",
        "../outside.py",
        "/etc/passwd",
        "equity-pulse/src/readme.md",
    ]
    for path in forbidden:
        assert is_path_editable_by_watchdog(path) is False, f"Should have blocked {path}"

    # Verify real repo_root checks (canonical file allowed; symlink to protected file blocked)
    src_dir = tmp_path / "equity-pulse" / "src"
    src_dir.mkdir(parents=True)
    ok_file = src_dir / "helper.py"
    ok_file.write_text("x = 1\n", encoding="utf-8")
    prot_file = src_dir / "watchdog.py"
    prot_file.write_text("y = 2\n", encoding="utf-8")
    assert is_path_editable_by_watchdog("equity-pulse/src/helper.py", tmp_path) is True
    assert is_path_editable_by_watchdog("equity-pulse/src/watchdog.py", tmp_path) is False
    sym_file = src_dir / "sneaky.py"
    try:
        sym_file.symlink_to(prot_file)
    except OSError:
        pass
    else:
        assert is_path_editable_by_watchdog("equity-pulse/src/sneaky.py", tmp_path) is False


def test_log_scrubber_and_personal_section_stripping() -> None:
    raw = (
        "token=ghp_1234567890123456789012345 "
        "url=https://discord.com/api/webhooks/999/secretToken "
        "key=AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz1234 "
        "https://api.stlouisfed.org/?api_key=MYSECRETKEY123&foo=1"
    )
    cleaned = sanitize_log_snippet(raw)
    assert "ghp_1234567890" not in cleaned
    assert "secretToken" not in cleaned
    assert "AIzaSyAbCdEf" not in cleaned
    assert "MYSECRETKEY123" not in cleaned

    md = (
        "# Equity Pulse Daily Research Brief — 2026-12-23\n\n"
        "## Market Regime\nVIX 17.0, choppy.\n\n"
        "### Portfolio Action Plan\nAccount $386,700 GOOG 38.8%\n\n"
        "## Investing Recommendations (Long)\nNo setups today.\n"
    )
    public_md = strip_personal_sections(md)
    assert "Market Regime" in public_md
    assert "Investing Recommendations" in public_md
    assert "386,700" not in public_md
    assert "GOOG" not in public_md
    assert "x-goog-api-key: [REDACTED]" in sanitize_log_snippet("x-goog-api-key: TOPSECRET123456")


def test_budgeted_llm_enforces_hard_call_cap() -> None:
    class _Stub:
        model = "gemini-3.5-flash"

        def generate(self, sys_p: str, usr_p: str, max_tokens: int = 1000) -> str:
            return "ok"

    b = _BudgetedLlm(_Stub(), max_calls=MAX_LLM_CALLS_PER_RUN)
    for _ in range(MAX_LLM_CALLS_PER_RUN):
        assert b.generate("s", "u") == "ok"
    with pytest.raises(WatchdogBudgetExceeded):
        b.generate("s", "u")


def test_deterministic_observer_detects_failure_critic_skipped_and_429() -> None:
    class _FakeGh:
        def list_recent_runs(self, *, per_page: int = 8) -> list[dict[str, Any]]:
            return [
                {
                    "id": 101,
                    "name": "Equity Pulse Daily Cloud Brief",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": "2026-12-23T13:00:00Z",
                    "updated_at": "2026-12-23T13:25:00Z",
                    "html_url": "https://github.com/o/r/actions/runs/101",
                },
                {
                    "id": 100,
                    "name": "Equity Pulse Daily Cloud Brief",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": "2026-12-22T13:00:00Z",
                    "updated_at": "2026-12-22T13:01:00Z",
                    "html_url": "https://github.com/o/r/actions/runs/100",
                },
            ]

        def fetch_run_log_tail(self, run_id: int, *, max_chars: int = 12_000) -> str:
            if run_id == 101:
                return '"critic_skipped": true\n"llm_errors": ["Gemini HTTP 429: quota"]\nNode.js 20 is deprecated'
            return 'File "/work/equity-pulse/src/ingest/sec_edgar.py", line 983\nNameError: name ref_date is not defined'

    findings, summaries = inspect_actions_runs(_FakeGh())  # type: ignore[arg-type]
    codes = {f.code for f in findings}
    assert len(summaries) == 2
    assert "CRITIC_SKIPPED" in codes
    assert "GEMINI_RATE_LIMIT_429" in codes
    assert "SLOW_CLOUD_RUN" in codes
    assert "ACTIONS_NODE20_DEPRECATION" in codes
    assert "WORKFLOW_FAILURE" in codes
    wf = next(f for f in findings if f.code == "WORKFLOW_FAILURE")
    assert wf.suggested_file == "equity-pulse/src/ingest/sec_edgar.py"
    assert wf.auto_fixable is True


def test_draft_pr_pipeline_requires_all_three_gates(tmp_path: Path) -> None:
    # Set up synthetic repo with one editable file
    target_rel = "equity-pulse/src/sample_mod.py"
    target_file = tmp_path / target_rel
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    finding = WatchdogFinding(
        severity="P0",
        code="WORKFLOW_FAILURE",
        title="add() subtracts instead of adding",
        detail="AssertionError in add(2, 3)",
        suggested_file=target_rel,
        auto_fixable=True,
    )

    class _FakeGh:
        token = ""

        def __init__(self) -> None:
            self.prs: list[dict[str, Any]] = []

        def count_today_watchdog_prs(self, _as_of: dt.date) -> int:
            return 0

        def create_draft_pr(self, *, title: str, head_branch: str, body: str, base: str = "main") -> dict[str, Any]:
            pr = {"number": 7, "url": "https://github.com/o/r/pull/7", "draft": True, "head": head_branch}
            self.prs.append(pr)
            return pr

    class _LlmRejectSecurity:
        model = "gemini-3.5-flash"

        def __init__(self) -> None:
            self.step = 0

        def generate(self, sys_p: str, usr_p: str, max_tokens: int = 2000) -> str:
            self.step += 1
            if self.step == 1:
                return json.dumps(
                    {
                        "branch_slug": "fix-add",
                        "pr_title": "Fix add() operator",
                        "rationale": "Use + instead of -",
                        "target": "return a - b",
                        "replacement": "return a + b",
                    }
                )
            return json.dumps({"approved": False, "max_severity": "HIGH", "notes": "Simulated security block"})

    def _ok_cmd(cmd: list[str], cwd: Path) -> tuple[int, str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "main"
        if cmd[:2] == ["git", "diff"]:
            return 0, "-    return a - b\n+    return a + b"
        return 0, "ok"

    gh1 = _FakeGh()
    res_blocked = attempt_safe_draft_pr(
        repo_root=tmp_path,
        finding=finding,
        llm=_BudgetedLlm(_LlmRejectSecurity()),
        gh_client=gh1,  # type: ignore[arg-type]
        as_of=dt.date(2026, 12, 23),
        cmd_runner=_ok_cmd,
    )
    assert res_blocked["opened"] is False
    assert "Gate C" in res_blocked["reason"]
    assert len(gh1.prs) == 0
    # Original file must be restored cleanly after failed gate
    assert "return a - b" in target_file.read_text(encoding="utf-8")

    # Now test full 3-gate pass -> opens Draft PR on watchdog/ branch
    class _LlmApprove:
        model = "gemini-3.5-flash"

        def __init__(self) -> None:
            self.step = 0

        def generate(self, sys_p: str, usr_p: str, max_tokens: int = 2000) -> str:
            self.step += 1
            if self.step == 1:
                return json.dumps(
                    {
                        "branch_slug": "fix-add",
                        "pr_title": "Fix add() operator",
                        "rationale": "Use + instead of -",
                        "target": "return a - b",
                        "replacement": "return a + b",
                    }
                )
            return json.dumps({"approved": True, "max_severity": "NONE", "notes": "Clean 1-line fix"})

    gh2 = _FakeGh()
    res_ok = attempt_safe_draft_pr(
        repo_root=tmp_path,
        finding=finding,
        llm=_BudgetedLlm(_LlmApprove()),
        gh_client=gh2,  # type: ignore[arg-type]
        as_of=dt.date(2026, 12, 23),
        cmd_runner=_ok_cmd,
    )
    assert res_ok["opened"] is True
    assert res_ok["branch"] == "watchdog/2026-12-23-fix-add"
    assert gh2.prs[0]["draft"] is True


def test_watchdog_workflow_has_zero_brokerage_or_portfolio_secrets() -> None:
    wf_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "equity-pulse-watchdog.yml"
    raw = wf_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    for forbidden_secret in (
        "SCHWAB_APP_KEY",
        "SCHWAB_APP_SECRET",
        "EP_SCHWAB_TOKENS_B64",
        "EP_POSITIONS_CSV_B64",
        "EP_ORDERS_CSV_B64",
        "EP_REMINDERS_JSON_B64",
    ):
        assert forbidden_secret not in raw, f"Watchdog workflow must never receive {forbidden_secret}"
    assert doc["permissions"]["actions"] == "read"


def test_run_watchdog_observe_only_uses_zero_tokens(tmp_path: Path) -> None:
    out = run_watchdog(
        as_of=dt.date(2026, 12, 23),
        mode="observe-only",
        allow_pr=False,
        dry_run=True,
        repo_root=tmp_path,
        data_dir=tmp_path,
        reports_dir=tmp_path,
        gh_client=None,
        llm_client=None,
    )
    assert out["ok"] is True
    assert out["ai_calls_used"] == 0
