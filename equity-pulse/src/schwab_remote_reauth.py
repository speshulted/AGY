"""Zero-dependency remote Schwab 7-day OAuth re-auth helper for GitHub Actions.

Uses Python standard library ONLY so the `schwab-remote-reauth.yml` workflow can execute
in ~5-8 seconds without running `pip install -r requirements.txt` (well within Schwab's
short authorization-code expiry window).

Security invariants:
- Strictly read-only Schwab endpoints ONLY (OAuth token endpoint + GET /marketdata/v1/quotes).
- Refuses to open re-auth issues or process issue comments if the GitHub repository is public.
- Enforces `comment_author == repo_owner` and `[schwab-reauth]` issue title marker.
- Immediately deletes the user's comment containing the redirect URL after processing.
- Never prints tokens, authorization codes, or Base64 secret payloads to stdout/stderr.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCHWAB_AUTHORIZE_URL = "https://api.schwabapi.com/v1/oauth/authorize"
SCHWAB_TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
SCHWAB_QUOTES_URL = "https://api.schwabapi.com/marketdata/v1/quotes"
DEFAULT_CALLBACK_URL = "https://127.0.0.1"
DEFAULT_WARN_HOURS = 24.0
ISSUE_MARKER = "[schwab-reauth]"
GITHUB_API_BASE = "https://api.github.com"

_ALLOWED_SCHWAB_ENDPOINTS = (
    ("POST", SCHWAB_TOKEN_URL),
    ("GET", SCHWAB_QUOTES_URL),
)
_CALLBACK_URL_RE = re.compile(r"https?://[^\s<>\"']*?[?&]code=[^\s<>\"']+", re.IGNORECASE)
_RAW_CODE_RE = re.compile(r"^(?:C0\.[A-Za-z0-9._~%+\-=/]{20,})$")


class RemoteReauthError(RuntimeError):
    """Raised when remote Schwab OAuth exchange or GitHub secret update fails."""


def _assert_readonly_schwab_call(method: str, url: str) -> None:
    m = method.upper().strip()
    clean_url = url.split("?", 1)[0].rstrip("/")
    for allowed_m, allowed_u in _ALLOWED_SCHWAB_ENDPOINTS:
        if m == allowed_m and clean_url == allowed_u.rstrip("/"):
            return
    raise RemoteReauthError(f"Blocked non-allowlisted Schwab request: {m} {clean_url}")


def build_authorize_url(app_key: str, callback_url: str = DEFAULT_CALLBACK_URL) -> str:
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": app_key.strip(),
            "redirect_uri": (callback_url or DEFAULT_CALLBACK_URL).strip(),
        }
    )
    return f"{SCHWAB_AUTHORIZE_URL}?{params}"


def extract_code_from_comment(comment_body: str) -> str | None:
    """Extract a URL-decoded Schwab OAuth authorization code from an issue comment or email reply.

    Returns None when the comment does not contain a callback URL or Schwab `C0.` code,
    so normal prose comments do not trigger token exchange.
    """
    text = str(comment_body or "").strip()
    if not text:
        return None
    # Strip markdown angle brackets or backticks around pasted URLs
    match = _CALLBACK_URL_RE.search(text)
    if match:
        raw_url = match.group(0).rstrip(".,;)`]>\"'")
        parsed = urllib.parse.urlparse(raw_url)
        qs = urllib.parse.parse_qs(parsed.query)
        codes = qs.get("code")
        if codes and codes[0].strip():
            return urllib.parse.unquote(codes[0].strip())
    # Fallback: single-line raw Schwab authorization code (e.g., `C0.b2F1dGgy...`)
    first_line = text.splitlines()[0].strip().strip("`<>\"'")
    if "code=" in first_line:
        qs2 = urllib.parse.parse_qs(first_line.split("?", 1)[-1])
        codes2 = qs2.get("code")
        if codes2 and codes2[0].strip():
            return urllib.parse.unquote(codes2[0].strip())
    if _RAW_CODE_RE.match(first_line):
        return urllib.parse.unquote(first_line)
    return None


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 20.0,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), body
    except urllib.error.URLError as exc:
        return 0, str(exc.reason)


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "EquityPulse-SchwabRemoteReauth/1.0",
    }


def is_github_repo_private(
    repo: str,
    gh_token: str,
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> bool | None:
    """Return True if GitHub repo is private, False if public, None if check failed."""
    if not repo or not gh_token:
        return None
    status, body = http_fn("GET", f"{GITHUB_API_BASE}/repos/{repo}", headers=_github_headers(gh_token))
    if status != 200:
        return None
    try:
        data = json.loads(body)
        if isinstance(data, dict) and "private" in data:
            return bool(data["private"])
    except Exception:
        return None
    return None


def send_discord_message(
    webhook_url: str,
    content: str,
    *,
    dry_run: bool = False,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> bool:
    url = str(webhook_url or "").strip()
    if dry_run or not url:
        return False
    payload = json.dumps({"content": str(content)[:1950]}).encode("utf-8")
    status, _ = http_fn(
        "POST",
        url,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "EquityPulse-SchwabRemoteReauth/1.0",
        },
        data=payload,
    )
    return 200 <= status < 300


def check_token_expiry(
    token_path: Path,
    *,
    app_key: str,
    app_secret: str,
    warn_before_hours: float = DEFAULT_WARN_HOURS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Inspect local `data/schwab_tokens.json` without any third-party imports."""
    if not (app_key.strip() and app_secret.strip()):
        return {
            "configured": False,
            "reauth_needed": False,
            "status_code": "NOT_CONFIGURED",
            "refresh_expires_in_hours": None,
            "refresh_expires_at": None,
            "message": "Schwab API credentials are not configured.",
        }
    if not token_path.exists():
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "MISSING_TOKEN",
            "refresh_expires_in_hours": 0.0,
            "refresh_expires_at": None,
            "message": "Schwab OAuth token file is missing. Sign in to generate a fresh 7-day token.",
        }
    try:
        tok = json.loads(token_path.read_text(encoding="utf-8"))
    except Exception:
        tok = {}
    ref_exp = float((tok or {}).get("refresh_expires_at") or 0.0)
    if not (tok or {}).get("refresh_token") or ref_exp <= 0.0:
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "MISSING_TOKEN",
            "refresh_expires_in_hours": 0.0,
            "refresh_expires_at": None,
            "message": "Schwab refresh token is missing or unreadable. Sign in to re-authenticate.",
        }
    now = float(now_ts if now_ts is not None else time.time())
    hours_left = (ref_exp - now) / 3600.0
    exp_iso = dt.datetime.fromtimestamp(ref_exp, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if hours_left <= 0.0:
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "EXPIRED",
            "refresh_expires_in_hours": 0.0,
            "refresh_expires_at": exp_iso,
            "message": f"Schwab 7-day refresh token expired on {exp_iso}. Sign in to restore live quotes and sync.",
        }
    if hours_left <= float(warn_before_hours):
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "EXPIRING_SOON",
            "refresh_expires_in_hours": round(hours_left, 1),
            "refresh_expires_at": exp_iso,
            "message": f"Schwab 7-day refresh token expires in {hours_left:.1f} hours ({exp_iso}).",
        }
    return {
        "configured": True,
        "reauth_needed": False,
        "status_code": "OK",
        "refresh_expires_in_hours": round(hours_left, 1),
        "refresh_expires_at": exp_iso,
        "message": f"Schwab 7-day refresh token is healthy ({hours_left / 24.0:.1f} days remaining; expires {exp_iso}).",
    }


def _find_or_create_reauth_issue(
    repo: str,
    gh_token: str,
    *,
    auth_url: str,
    status_info: dict[str, Any],
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> dict[str, Any]:
    headers = _github_headers(gh_token)
    status, body = http_fn("GET", f"{GITHUB_API_BASE}/repos/{repo}/issues?state=open&per_page=30", headers=headers)
    if status == 200:
        try:
            issues = json.loads(body)
            for item in issues if isinstance(issues, list) else []:
                if isinstance(item, dict) and not item.get("pull_request") and ISSUE_MARKER in str(item.get("title") or ""):
                    return {
                        "issue_created": False,
                        "issue_reused": True,
                        "issue_number": item.get("number"),
                        "issue_url": item.get("html_url"),
                    }
        except Exception:
            pass

    exp_label = status_info.get("refresh_expires_at") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    title = f"{ISSUE_MARKER} Schwab 7-Day Re-Auth Needed ({exp_label})"
    issue_body = (
        f"### Automatic Schwab 7-Day Re-Auth Trigger\n\n"
        f"{status_info.get('message', '')}\n\n"
        f"**Complete re-auth from your phone in 3 steps (~30 seconds):**\n"
        f"1. Tap your Schwab sign-in link and approve access:\n"
        f"   {auth_url}\n"
        f"2. Copy the full `https://127.0.0.1/?code=...` URL from your phone browser address bar "
        f"(the page-not-found error on your phone is normal).\n"
        f"3. Paste that URL as a **comment below** (or reply to this email) within 30 seconds.\n\n"
        f"GitHub Actions will trigger automatically, exchange the code, update `EP_SCHWAB_TOKENS_B64`, "
        f"delete your comment, close this issue, and confirm in Discord.\n"
    )
    payload = json.dumps({"title": title, "body": issue_body}).encode("utf-8")
    c_status, c_body = http_fn(
        "POST",
        f"{GITHUB_API_BASE}/repos/{repo}/issues",
        headers={**headers, "Content-Type": "application/json"},
        data=payload,
    )
    if 200 <= c_status < 300:
        try:
            created = json.loads(c_body)
            return {
                "issue_created": True,
                "issue_reused": False,
                "issue_number": created.get("number"),
                "issue_url": created.get("html_url"),
            }
        except Exception:
            pass
    return {"issue_created": False, "issue_reused": False, "issue_error": f"HTTP {c_status}"}


def _load_alert_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_alert_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def trigger_if_due(
    *,
    token_path: Path | None = None,
    state_path: Path | None = None,
    warn_before_hours: float = DEFAULT_WARN_HOURS,
    dry_run: bool = False,
    force: bool = False,
    now_ts: float | None = None,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> dict[str, Any]:
    """Automatically open a private GitHub Issue and send a Discord reminder when Schwab token is due."""
    root = Path(__file__).resolve().parents[1]
    t_path = Path(token_path or (root / "data" / "schwab_tokens.json"))
    st_path = Path(state_path or (root / "data" / "schwab_reauth_alert_state.json"))

    app_key = os.environ.get("SCHWAB_APP_KEY", "").strip()
    app_secret = os.environ.get("SCHWAB_APP_SECRET", "").strip()
    callback_url = os.environ.get("SCHWAB_CALLBACK_URL", "").strip() or DEFAULT_CALLBACK_URL
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    gh_token = (os.environ.get("GITHUB_TOKEN", "") or os.environ.get("EP_SECRETS_ADMIN_TOKEN", "")).strip()
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    info = check_token_expiry(
        t_path,
        app_key=app_key,
        app_secret=app_secret,
        warn_before_hours=warn_before_hours,
        now_ts=now_ts,
    )
    result: dict[str, Any] = dict(info, issue_created=False, issue_reused=False, discord_sent=False)

    if not info["configured"] or (not info["reauth_needed"] and not force):
        return result

    auth_url = build_authorize_url(app_key, callback_url)
    issue_url: str | None = None
    repo_private: bool | None = None

    if repo and gh_token:
        repo_private = is_github_repo_private(repo, gh_token, http_fn=http_fn)
        result["repo_private"] = repo_private
        if repo_private is True and not dry_run:
            issue_res = _find_or_create_reauth_issue(
                repo,
                gh_token,
                auth_url=auth_url,
                status_info=info,
                http_fn=http_fn,
            )
            result.update(issue_res)
            issue_url = issue_res.get("issue_url")

    # Deduplicate Discord pings to once per UTC date per status code (unless force)
    today_key = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    prior = _load_alert_state(st_path)
    alert_key = f"{today_key}|schwab_remote_reauth|{info['status_code']}"
    if force or alert_key not in prior:
        if repo and repo_private is False:
            msg = (
                f"**Equity Pulse — Schwab 7-Day Re-Auth Blocked (Public Repo)**\n"
                f"{info['message']}\n"
                f"Switch `{repo}` to **Private** in GitHub Settings -> Danger Zone so automatic Issue re-auth can run safely."
            )
        elif issue_url:
            msg = (
                f"**Equity Pulse — Schwab 7-Day Re-Auth Needed ({info['status_code'].replace('_', ' ')})**\n"
                f"{info['message']}\n\n"
                f"1. **Sign in to Schwab:** {auth_url}\n"
                f"2. **Copy** the `https://127.0.0.1/?code=...` URL from your phone browser.\n"
                f"3. **Reply on this private issue** (triggers auto-renewal in ~8s): {issue_url}"
            )
        else:
            msg = (
                f"**Equity Pulse — Schwab 7-Day Re-Auth Needed ({info['status_code'].replace('_', ' ')})**\n"
                f"{info['message']}\n"
                f"Sign in to Schwab: {auth_url}"
            )
        sent = send_discord_message(discord_url, msg, dry_run=dry_run, http_fn=http_fn)
        result["discord_sent"] = sent
        if sent and not dry_run:
            prior[alert_key] = today_key
            _save_alert_state(st_path, prior)
    else:
        result["discord_skipped"] = "already_notified_today"

    return result


def exchange_code_stdlib(
    code: str,
    *,
    app_key: str,
    app_secret: str,
    callback_url: str = DEFAULT_CALLBACK_URL,
    now_ts: float | None = None,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> dict[str, Any]:
    """Exchange a Schwab OAuth authorization code using Python stdlib only."""
    _assert_readonly_schwab_call("POST", SCHWAB_TOKEN_URL)
    basic = base64.b64encode(f"{app_key.strip()}:{app_secret.strip()}".encode("utf-8")).decode("ascii")
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code.strip(),
            "redirect_uri": (callback_url or DEFAULT_CALLBACK_URL).strip(),
        }
    ).encode("utf-8")
    status, body = http_fn(
        "POST",
        SCHWAB_TOKEN_URL,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "EquityPulse-SchwabRemoteReauth/1.0",
        },
        data=form,
    )
    if status != 200:
        raise RemoteReauthError(
            f"Schwab token exchange failed (HTTP {status}). The authorization code may have expired (>30-60s)."
        )
    data = json.loads(body)
    if not isinstance(data, dict) or not data.get("access_token") or not data.get("refresh_token"):
        raise RemoteReauthError("Schwab token response did not include access_token and refresh_token.")

    now = float(now_ts if now_ts is not None else time.time())
    expires_in = float(data.get("expires_in") or 1800)
    return {
        "access_token": str(data["access_token"]),
        "refresh_token": str(data["refresh_token"]),
        "token_type": str(data.get("token_type") or "Bearer"),
        "scope": str(data.get("scope") or "api"),
        "obtained_at": dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).isoformat(),
        "access_expires_at": round(now + expires_in, 2),
        "refresh_expires_at": round(now + 7 * 86400.0, 2),
    }


def verify_spy_quote_stdlib(
    access_token: str,
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> float | None:
    """Verify the new read-only token against GET /marketdata/v1/quotes?symbols=SPY."""
    url = f"{SCHWAB_QUOTES_URL}?symbols=SPY&fields=quote"
    _assert_readonly_schwab_call("GET", url)
    status, body = http_fn(
        "GET",
        url,
        headers={
            "Authorization": f"Bearer {access_token.strip()}",
            "Accept": "application/json",
            "User-Agent": "EquityPulse-SchwabRemoteReauth/1.0",
        },
    )
    if status != 200:
        return None
    try:
        data = json.loads(body)
        q = (data.get("SPY") or {}).get("quote") or {}
        price = q.get("lastPrice") or q.get("mark") or q.get("closePrice")
        return float(price) if price is not None else None
    except Exception:
        return None


def _update_github_secret_cli(repo: str, secret_name: str, secret_value: str, admin_token: str) -> None:
    """Write an encrypted repository secret via `gh secret set` reading from stdin (never argv/stdout)."""
    if not admin_token.strip():
        raise RemoteReauthError(
            "Missing EP_SECRETS_ADMIN_TOKEN repository secret. "
            "Create a fine-grained PAT on this repo with Secrets: Read and write."
        )
    env = dict(os.environ)
    env["GH_TOKEN"] = admin_token.strip()
    proc = subprocess.run(
        ["gh", "secret", "set", secret_name, "--repo", repo],
        input=secret_value,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RemoteReauthError(f"gh secret set failed (exit {proc.returncode}): {(proc.stderr or '').strip()[:200]}")


def _delete_issue_comment(
    repo: str,
    comment_id: str,
    gh_token: str,
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> bool:
    if not (repo and comment_id and gh_token):
        return False
    status, _ = http_fn(
        "DELETE",
        f"{GITHUB_API_BASE}/repos/{repo}/issues/comments/{comment_id}",
        headers=_github_headers(gh_token),
    )
    return 200 <= status < 300


def _post_issue_comment(
    repo: str,
    issue_number: str,
    gh_token: str,
    body_text: str,
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> bool:
    if not (repo and issue_number and gh_token):
        return False
    payload = json.dumps({"body": body_text}).encode("utf-8")
    status, _ = http_fn(
        "POST",
        f"{GITHUB_API_BASE}/repos/{repo}/issues/{issue_number}/comments",
        headers={**_github_headers(gh_token), "Content-Type": "application/json"},
        data=payload,
    )
    return 200 <= status < 300


def _close_issue(
    repo: str,
    issue_number: str,
    gh_token: str,
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
) -> bool:
    if not (repo and issue_number and gh_token):
        return False
    payload = json.dumps({"state": "closed"}).encode("utf-8")
    status, _ = http_fn(
        "PATCH",
        f"{GITHUB_API_BASE}/repos/{repo}/issues/{issue_number}",
        headers={**_github_headers(gh_token), "Content-Type": "application/json"},
        data=payload,
    )
    return 200 <= status < 300


def complete_from_comment(
    *,
    http_fn: Callable[..., tuple[int, str]] = _http_request,
    secret_setter: Callable[[str, str, str, str], None] = _update_github_secret_cli,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Complete Schwab OAuth exchange automatically when the repo owner replies on a `[schwab-reauth]` issue."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    repo_owner = os.environ.get("REPO_OWNER", "").strip()
    comment_author = os.environ.get("COMMENT_AUTHOR", "").strip()
    issue_number = os.environ.get("ISSUE_NUMBER", "").strip()
    issue_title = os.environ.get("ISSUE_TITLE", "").strip()
    comment_id = os.environ.get("COMMENT_ID", "").strip()
    comment_body = os.environ.get("COMMENT_BODY", "")
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    admin_token = os.environ.get("EP_SECRETS_ADMIN_TOKEN", "").strip()
    app_key = os.environ.get("SCHWAB_APP_KEY", "").strip()
    app_secret = os.environ.get("SCHWAB_APP_SECRET", "").strip()
    callback_url = os.environ.get("SCHWAB_CALLBACK_URL", "").strip() or DEFAULT_CALLBACK_URL
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    if ISSUE_MARKER not in issue_title:
        return {"ok": True, "skipped": "not_reauth_issue"}

    if not repo_owner or comment_author.lower() != repo_owner.lower():
        return {"ok": False, "skipped": "unauthorized_comment_author"}

    code = extract_code_from_comment(comment_body)
    if not code:
        return {"ok": True, "skipped": "no_auth_code_in_comment"}

    issue_tok = gh_token or admin_token
    repo_private = is_github_repo_private(repo, issue_tok, http_fn=http_fn)
    if repo_private is not True:
        _delete_issue_comment(repo, comment_id, issue_tok, http_fn=http_fn)
        warn = (
            "Blocked remote Schwab re-auth because this repository is not confirmed Private. "
            "Your comment was deleted immediately. Switch the repository to Private and retry."
        )
        _post_issue_comment(repo, issue_number, issue_tok, warn, http_fn=http_fn)
        send_discord_message(discord_url, f"**Equity Pulse — Schwab Re-Auth Blocked**\n{warn}", http_fn=http_fn)
        return {"ok": False, "error": "repo_not_private", "comment_deleted": True}

    if not (app_key and app_secret):
        _delete_issue_comment(repo, comment_id, issue_tok, http_fn=http_fn)
        return {"ok": False, "error": "missing_schwab_credentials", "comment_deleted": True}

    comment_deleted = False
    try:
        stored = exchange_code_stdlib(
            code,
            app_key=app_key,
            app_secret=app_secret,
            callback_url=callback_url,
            now_ts=now_ts,
            http_fn=http_fn,
        )
        token_b64 = base64.b64encode(json.dumps(stored, indent=2).encode("utf-8")).decode("ascii")
        secret_setter(repo, "EP_SCHWAB_TOKENS_B64", token_b64, admin_token)
        spy_price = verify_spy_quote_stdlib(stored["access_token"], http_fn=http_fn)
        exp_iso = dt.datetime.fromtimestamp(float(stored["refresh_expires_at"]), tz=dt.timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except Exception as exc:
        comment_deleted = _delete_issue_comment(repo, comment_id, issue_tok, http_fn=http_fn)
        auth_url = build_authorize_url(app_key, callback_url)
        retry_msg = (
            f"Schwab remote re-auth failed: {exc}\n\n"
            f"Your comment was deleted automatically. Sign in again and paste the fresh redirect URL within 30 seconds:\n"
            f"{auth_url}"
        )
        _post_issue_comment(repo, issue_number, issue_tok, retry_msg, http_fn=http_fn)
        send_discord_message(
            discord_url,
            f"**Equity Pulse — Schwab Re-Auth Retry Needed**\n{exc}\nOpen the GitHub issue and paste a fresh redirect URL.",
            http_fn=http_fn,
        )
        return {"ok": False, "error": str(exc), "comment_deleted": comment_deleted}

    comment_deleted = _delete_issue_comment(repo, comment_id, issue_tok, http_fn=http_fn)
    spy_note = f"Verified live `SPY` quote: `${spy_price:.2f}`." if spy_price is not None else "Token saved."
    done_msg = (
        f"Schwab 7-day OAuth token renewed automatically.\n\n"
        f"- **Valid until:** `{exp_iso}` (~7.0 days)\n"
        f"- **Read-only check:** {spy_note}\n"
        f"- **Secret updated:** `EP_SCHWAB_TOKENS_B64`\n"
        f"- **Cleanup:** Your pasted redirect URL comment was deleted."
    )
    _post_issue_comment(repo, issue_number, issue_tok, done_msg, http_fn=http_fn)
    closed = _close_issue(repo, issue_number, issue_tok, http_fn=http_fn)
    discord_sent = send_discord_message(
        discord_url,
        f"**Equity Pulse — Schwab 7-Day Re-Auth Complete**\n"
        f"Renewed automatically until `{exp_iso}`.\n{spy_note}",
        http_fn=http_fn,
    )
    return {
        "ok": True,
        "refresh_expires_at": exp_iso,
        "spy_price": spy_price,
        "comment_deleted": comment_deleted,
        "issue_closed": closed,
        "discord_sent": discord_sent,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="schwab_remote_reauth")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_trig = sub.add_parser("trigger-if-due")
    p_trig.add_argument("--warn-hours", type=float, default=DEFAULT_WARN_HOURS)
    p_trig.add_argument("--dry-run", action="store_true")
    p_trig.add_argument("--force", action="store_true")

    sub.add_parser("complete-from-comment")

    args = parser.parse_args(argv)
    if args.cmd == "trigger-if-due":
        res = trigger_if_due(warn_before_hours=args.warn_hours, dry_run=args.dry_run, force=args.force)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "complete-from-comment":
        res = complete_from_comment()
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
