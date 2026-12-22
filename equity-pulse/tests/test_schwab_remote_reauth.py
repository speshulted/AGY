"""Hermetic unit tests for zero-dependency remote Schwab 7-day OAuth re-auth."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest

from src import schwab_remote_reauth as srr


def test_extract_code_from_comment_variants() -> None:
    # Full callback URL
    url = "https://127.0.0.1/?code=C0.b2F1dGgy%40abc123&session=xyz"
    assert srr.extract_code_from_comment(url) == "C0.b2F1dGgy@abc123"

    # Embedded inside a mobile email reply with quoted history
    email_reply = (
        "Here it is:\n"
        "https://127.0.0.1/?code=C0.emailCode%2B99&session=s1\n\n"
        "On Mon, Dec 28, Equity Pulse wrote:\n> Tap your Schwab link"
    )
    assert srr.extract_code_from_comment(email_reply) == "C0.emailCode+99"

    # Wrapped in markdown backticks
    assert srr.extract_code_from_comment("`https://127.0.0.1/?code=C0.tickCode123`") == "C0.tickCode123"

    # Raw C0. authorization code
    raw = "C0." + "A" * 30
    assert srr.extract_code_from_comment(raw) == raw

    # Normal prose should be ignored
    assert srr.extract_code_from_comment("I will do this after dinner.") is None
    assert srr.extract_code_from_comment("") is None


def test_assert_readonly_blocks_order_endpoints() -> None:
    srr._assert_readonly_schwab_call("POST", srr.SCHWAB_TOKEN_URL)
    srr._assert_readonly_schwab_call("GET", srr.SCHWAB_QUOTES_URL + "?symbols=SPY")

    with pytest.raises(srr.RemoteReauthError):
        srr._assert_readonly_schwab_call("POST", "https://api.schwabapi.com/trader/v1/accounts/123/orders")
    with pytest.raises(srr.RemoteReauthError):
        srr._assert_readonly_schwab_call("DELETE", "https://api.schwabapi.com/trader/v1/accounts/123/orders/99")


def test_trigger_if_due_opens_issue_and_notifies_on_private_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_800_000_000.0
    tok_path = tmp_path / "schwab_tokens.json"
    st_path = tmp_path / "alert_state.json"
    tok_path.write_text(
        json.dumps({"refresh_token": "ref123", "refresh_expires_at": now + 10 * 3600.0}),
        encoding="utf-8",
    )

    monkeypatch.setenv("SCHWAB_APP_KEY", "test_app_key")
    monkeypatch.setenv("SCHWAB_APP_SECRET", "test_app_secret")
    monkeypatch.setenv("SCHWAB_CALLBACK_URL", "https://127.0.0.1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "speshulted/AGY")
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok_123")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/tok")

    calls: list[tuple[str, str, str]] = []
    open_issues: list[dict[str, Any]] = []

    def fake_http(method: str, url: str, *, headers=None, data=None, timeout=20.0) -> tuple[int, str]:
        body_str = data.decode("utf-8") if isinstance(data, bytes) else ""
        calls.append((method, url, body_str))
        if method == "GET" and url.endswith("/repos/speshulted/AGY"):
            return 200, json.dumps({"private": True})
        if method == "GET" and "/issues?state=open" in url:
            return 200, json.dumps(open_issues)
        if method == "POST" and url.endswith("/repos/speshulted/AGY/issues"):
            created = {"number": 42, "title": "[schwab-reauth] Schwab 7-Day Re-Auth", "html_url": "https://github.com/speshulted/AGY/issues/42"}
            open_issues.append(created)
            return 201, json.dumps(created)
        if method == "POST" and "discord.com" in url:
            return 204, ""
        return 404, ""

    res1 = srr.trigger_if_due(token_path=tok_path, state_path=st_path, now_ts=now, http_fn=fake_http)
    assert res1["reauth_needed"] is True
    assert res1["status_code"] == "EXPIRING_SOON"
    assert res1["repo_private"] is True
    assert res1["issue_created"] is True
    assert res1["issue_number"] == 42
    assert res1["discord_sent"] is True

    # Verify Discord message included both Schwab link and GitHub issue link
    discord_payloads = [b for m, u, b in calls if "discord.com" in u]
    assert len(discord_payloads) == 1
    assert "api.schwabapi.com/v1/oauth/authorize" in discord_payloads[0]
    assert "issues/42" in discord_payloads[0]

    # Second run same day: reuses existing open issue and deduplicates Discord alert
    res2 = srr.trigger_if_due(token_path=tok_path, state_path=st_path, now_ts=now, http_fn=fake_http)
    assert res2["issue_created"] is False
    assert res2["issue_reused"] is True
    assert res2["discord_sent"] is False
    assert res2.get("discord_skipped") == "already_notified_today"


def test_trigger_if_due_blocks_public_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_800_000_000.0
    tok_path = tmp_path / "schwab_tokens.json"
    st_path = tmp_path / "alert_state.json"
    tok_path.write_text(
        json.dumps({"refresh_token": "ref123", "refresh_expires_at": now + 5 * 3600.0}),
        encoding="utf-8",
    )

    monkeypatch.setenv("SCHWAB_APP_KEY", "test_app_key")
    monkeypatch.setenv("SCHWAB_APP_SECRET", "test_app_secret")
    monkeypatch.setenv("GITHUB_REPOSITORY", "speshulted/AGY")
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok_123")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/tok")

    issue_posts: list[str] = []
    discord_msgs: list[str] = []

    def fake_http(method: str, url: str, *, headers=None, data=None, timeout=20.0) -> tuple[int, str]:
        if method == "GET" and url.endswith("/repos/speshulted/AGY"):
            return 200, json.dumps({"private": False})
        if method == "POST" and url.endswith("/issues"):
            issue_posts.append(url)
            return 201, "{}"
        if method == "POST" and "discord.com" in url:
            discord_msgs.append(data.decode("utf-8"))
            return 204, ""
        return 404, ""

    res = srr.trigger_if_due(token_path=tok_path, state_path=st_path, now_ts=now, http_fn=fake_http)
    assert res["repo_private"] is False
    assert res["issue_created"] is False
    assert issue_posts == []
    assert len(discord_msgs) == 1
    assert "Public Repo" in discord_msgs[0]


def test_complete_from_comment_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_800_000_000.0
    monkeypatch.setenv("GITHUB_REPOSITORY", "speshulted/AGY")
    monkeypatch.setenv("REPO_OWNER", "speshulted")
    monkeypatch.setenv("COMMENT_AUTHOR", "speshulted")
    monkeypatch.setenv("ISSUE_NUMBER", "42")
    monkeypatch.setenv("ISSUE_TITLE", "[schwab-reauth] Schwab 7-Day Re-Auth Needed")
    monkeypatch.setenv("COMMENT_ID", "99001")
    monkeypatch.setenv("COMMENT_BODY", "https://127.0.0.1/?code=C0.freshCode123&session=abc")
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok")
    monkeypatch.setenv("EP_SECRETS_ADMIN_TOKEN", "pat_tok")
    monkeypatch.setenv("SCHWAB_APP_KEY", "app_k")
    monkeypatch.setenv("SCHWAB_APP_SECRET", "app_s")
    monkeypatch.setenv("SCHWAB_CALLBACK_URL", "https://127.0.0.1")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/tok")

    saved_secrets: list[tuple[str, str, str, str]] = []
    gh_actions: list[tuple[str, str, str]] = []

    def fake_secret_setter(repo: str, name: str, value: str, token: str) -> None:
        saved_secrets.append((repo, name, value, token))

    def fake_http(method: str, url: str, *, headers=None, data=None, timeout=20.0) -> tuple[int, str]:
        body_str = data.decode("utf-8") if isinstance(data, bytes) else ""
        gh_actions.append((method, url, body_str))
        if method == "GET" and url.endswith("/repos/speshulted/AGY"):
            return 200, json.dumps({"private": True})
        if method == "POST" and url == srr.SCHWAB_TOKEN_URL:
            assert "code=C0.freshCode123" in body_str
            return 200, json.dumps({
                "access_token": "SECRET_ACCESS_TOKEN_DO_NOT_LEAK",
                "refresh_token": "SECRET_REFRESH_TOKEN_DO_NOT_LEAK",
                "expires_in": 1800,
                "token_type": "Bearer",
            })
        if method == "GET" and url.startswith(srr.SCHWAB_QUOTES_URL):
            return 200, json.dumps({"SPY": {"quote": {"lastPrice": 728.50}}})
        if method == "DELETE" and url.endswith("/issues/comments/99001"):
            return 204, ""
        if method == "POST" and url.endswith("/issues/42/comments"):
            assert "SECRET_ACCESS_TOKEN" not in body_str
            assert "SECRET_REFRESH_TOKEN" not in body_str
            return 201, "{}"
        if method == "PATCH" and url.endswith("/issues/42"):
            return 200, json.dumps({"state": "closed"})
        if method == "POST" and "discord.com" in url:
            assert "SECRET_ACCESS_TOKEN" not in body_str
            return 204, ""
        return 404, ""

    res = srr.complete_from_comment(http_fn=fake_http, secret_setter=fake_secret_setter, now_ts=now)
    assert res["ok"] is True
    assert res["spy_price"] == 728.50
    assert res["comment_deleted"] is True
    assert res["issue_closed"] is True
    assert res["discord_sent"] is True

    # Verify saved secret decodes to valid schwab_tokens.json
    assert len(saved_secrets) == 1
    repo, sname, b64_val, tok = saved_secrets[0]
    assert repo == "speshulted/AGY"
    assert sname == "EP_SCHWAB_TOKENS_B64"
    assert tok == "pat_tok"
    decoded = json.loads(base64.b64decode(b64_val).decode("utf-8"))
    assert decoded["access_token"] == "SECRET_ACCESS_TOKEN_DO_NOT_LEAK"
    assert decoded["refresh_token"] == "SECRET_REFRESH_TOKEN_DO_NOT_LEAK"
    assert decoded["refresh_expires_at"] == round(now + 7 * 86400.0, 2)


def test_complete_from_comment_rejects_non_owner_and_public_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "speshulted/AGY")
    monkeypatch.setenv("REPO_OWNER", "speshulted")
    monkeypatch.setenv("COMMENT_AUTHOR", "random_user")
    monkeypatch.setenv("ISSUE_NUMBER", "42")
    monkeypatch.setenv("ISSUE_TITLE", "[schwab-reauth] Schwab 7-Day Re-Auth")
    monkeypatch.setenv("COMMENT_ID", "555")
    monkeypatch.setenv("COMMENT_BODY", "https://127.0.0.1/?code=C0.abc123")

    res_unauth = srr.complete_from_comment()
    assert res_unauth["ok"] is False
    assert res_unauth["skipped"] == "unauthorized_comment_author"

    # Now switch author to owner, but repo is public -> must block AND delete comment
    monkeypatch.setenv("COMMENT_AUTHOR", "speshulted")
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    deleted = []

    def fake_http(method: str, url: str, *, headers=None, data=None, timeout=20.0) -> tuple[int, str]:
        if method == "GET" and url.endswith("/repos/speshulted/AGY"):
            return 200, json.dumps({"private": False})
        if method == "DELETE" and url.endswith("/issues/comments/555"):
            deleted.append(url)
            return 204, ""
        if method == "POST" and url.endswith("/issues/42/comments"):
            return 201, "{}"
        return 404, ""

    res_pub = srr.complete_from_comment(http_fn=fake_http)
    assert res_pub["ok"] is False
    assert res_pub["error"] == "repo_not_private"
    assert len(deleted) == 1


def test_complete_from_comment_expired_code_deletes_comment_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "speshulted/AGY")
    monkeypatch.setenv("REPO_OWNER", "speshulted")
    monkeypatch.setenv("COMMENT_AUTHOR", "speshulted")
    monkeypatch.setenv("ISSUE_NUMBER", "42")
    monkeypatch.setenv("ISSUE_TITLE", "[schwab-reauth] Schwab 7-Day Re-Auth")
    monkeypatch.setenv("COMMENT_ID", "777")
    monkeypatch.setenv("COMMENT_BODY", "https://127.0.0.1/?code=C0.expiredCode99")
    monkeypatch.setenv("GITHUB_TOKEN", "gh_tok")
    monkeypatch.setenv("EP_SECRETS_ADMIN_TOKEN", "pat_tok")
    monkeypatch.setenv("SCHWAB_APP_KEY", "app_k")
    monkeypatch.setenv("SCHWAB_APP_SECRET", "app_s")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")

    deleted = []
    closed = []

    def fake_http(method: str, url: str, *, headers=None, data=None, timeout=20.0) -> tuple[int, str]:
        if method == "GET" and url.endswith("/repos/speshulted/AGY"):
            return 200, json.dumps({"private": True})
        if method == "POST" and url == srr.SCHWAB_TOKEN_URL:
            return 400, json.dumps({"error": "invalid_grant"})
        if method == "DELETE" and url.endswith("/issues/comments/777"):
            deleted.append(url)
            return 204, ""
        if method == "POST" and url.endswith("/issues/42/comments"):
            return 201, "{}"
        if method == "PATCH" and url.endswith("/issues/42"):
            closed.append(url)
            return 200, "{}"
        return 404, ""

    res = srr.complete_from_comment(http_fn=fake_http)
    assert res["ok"] is False
    assert res["comment_deleted"] is True
    assert len(deleted) == 1
    assert closed == []  # Issue stays open for retry
