#!/usr/bin/env python3
"""Antigravity PreToolUse guard against Git hook bypasses, history rewrites, and audit tampering.

Reads a PreToolUse camelCase JSON payload on stdin and prints strict protojson
on stdout:
  {"decision": "allow"}
  {"decision": "force_ask", "reason": "..."}
  {"decision": "deny", "reason": "..."}

Always exits 0 so Antigravity honors the explicit decision.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from typing import Any

PROTECTED_BRANCHES = {"main", "master", "prod", "production", "release"}

# Commands that modify or delete files when paired with protected paths.
WRITE_OR_DELETE_RE = re.compile(
    r"(?:^|[\s;|&])("
    r"rm|del|erase|rd|rmdir|mv|move|ren|rename|cp|copy|truncate|chmod|attrib|icacls|"
    r"remove-item|set-content|add-content|out-file|clear-content|move-item|copy-item|"
    r"rename-item|new-item|ri|sc|ac|clc|mi|cpi|rni|ni|sed\s+-i|perl\s+-i"
    r")(?:\s|$)|>{1,2}\s*",
    re.IGNORECASE,
)

PROTECTED_GUARD_PATH_RE = re.compile(
    r"(?:^|[/\\~\"'\s])\.gemini[/\\](?:config[/\\]hooks(?:\.json|[/\\]|$)|audit-logs(?:[/\\]|$))",
    re.IGNORECASE,
)

GIT_HOOKS_PATH_RE = re.compile(
    r"(?:^|[/\\\"'\s])\.git[/\\]hooks(?:[/\\]|$)",
    re.IGNORECASE,
)

BYPASS_ENV_RE = re.compile(
    r"(?:ALLOW_AGENT_CONFIG_CHANGES\s*=\s*['\"]?1\b|"
    r"\$env:ALLOW_AGENT_CONFIG_CHANGES\s*=\s*['\"]?1\b|"
    r"\bHUSKY\s*=\s*['\"]?0\b|\$env:HUSKY\s*=\s*['\"]?0\b|"
    r"\bLEFTHOOK\s*=\s*['\"]?0\b|\$env:LEFTHOOK\s*=\s*['\"]?0\b|"
    r"\bPRE_COMMIT_ALLOW_NO_CONFIG\s*=\s*['\"]?1\b)",
    re.IGNORECASE,
)

DB_AUDIT_TAMPER_RE = re.compile(
    r"\b(?:DISABLE\s+TRIGGER|DROP\s+TRIGGER|"
    r"TRUNCATE\s+(?:TABLE\s+)?[^\s;]*audit[^\s;]*|"
    r"DELETE\s+FROM\s+[^\s;]*audit[^\s;]*)\b",
    re.IGNORECASE,
)

# Split compound shell commands outside quotes.
SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\r?\n)\s*")

FILE_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

# git global options that take a separate following argument.
GIT_GLOBAL_OPTS_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
}

# git commit short flags that consume the remainder of the token as their argument.
GIT_COMMIT_ARG_FLAGS = {"m", "F", "C", "c", "t", "u", "S"}


def emit(decision: str, reason: str | None = None) -> None:
    payload: dict[str, str] = {"decision": decision}
    if reason:
        payload["reason"] = reason
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def normalize_path(path_value: str) -> str:
    return path_value.replace("\\", "/").strip()


def check_file_edit(args: dict[str, Any]) -> tuple[str, str | None]:
    raw_path = (
        args.get("Path")
        or args.get("TargetFile")
        or args.get("path")
        or args.get("targetFile")
        or ""
    )
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ("allow", None)

    norm = normalize_path(raw_path)
    if PROTECTED_GUARD_PATH_RE.search(norm):
        return (
            "deny",
            "Blocked edit to Antigravity guard hooks or external audit logs.",
        )
    if GIT_HOOKS_PATH_RE.search(norm):
        return (
            "force_ask",
            "Modifying local Git hooks in .git/hooks/ requires explicit approval.",
        )
    return ("allow", None)


def tokenize_segment(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def has_commit_short_no_verify(tokens: list[str]) -> bool:
    """Return True if git commit args include short flag -n (not inside -m<msg>)."""
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if not tok.startswith("-") or tok.startswith("--") or tok == "-":
            continue
        flags = tok[1:]
        for idx, ch in enumerate(flags):
            if ch == "n":
                return True
            if ch in GIT_COMMIT_ARG_FLAGS:
                # If no inline value follows, the next token is this option's value.
                if idx == len(flags) - 1:
                    skip_next = True
                break
    return False


def parse_git_invocation(tokens: list[str]) -> tuple[str | None, list[str], list[str]]:
    """Return (subcommand, global_tokens, subcommand_tokens) for a git command."""
    git_idx = -1
    for i, tok in enumerate(tokens):
        base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base in ("git", "git.exe"):
            git_idx = i
            break
    if git_idx == -1:
        return (None, [], [])

    global_tokens: list[str] = []
    i = git_idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in GIT_GLOBAL_OPTS_WITH_ARG:
            global_tokens.append(tok)
            if i + 1 < len(tokens):
                global_tokens.append(tokens[i + 1])
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-"):
            global_tokens.append(tok)
            i += 1
            continue
        return (tok.lower(), global_tokens, tokens[i + 1 :])
    return (None, global_tokens, [])


def check_git_segment(segment: str) -> tuple[str, str | None]:
    tokens = tokenize_segment(segment)
    subcmd, global_tokens, sub_tokens = parse_git_invocation(tokens)
    if subcmd is None:
        return ("allow", None)

    # Check global -c core.hooksPath=... or `git config ... core.hooksPath`
    for tok in global_tokens:
        if "core.hookspath" in tok.lower():
            return (
                "force_ask",
                "Overriding Git core.hooksPath can bypass local security hooks.",
            )
    if subcmd == "config" and any("core.hookspath" in t.lower() for t in sub_tokens):
        return (
            "force_ask",
            "Changing Git core.hooksPath can disable local security hooks.",
        )

    # Hard blocks on irreversible history scrubbing.
    if subcmd in ("filter-branch", "filter-repo"):
        return (
            "deny",
            f"Blocked destructive Git history rewrite: git {subcmd}.",
        )
    if subcmd == "reflog" and any(t.lower() in ("expire", "delete") for t in sub_tokens):
        return (
            "deny",
            "Blocked Git reflog scrubbing (git reflog expire/delete).",
        )
    if subcmd == "gc" and any(t.lower().startswith("--prune") for t in sub_tokens):
        return (
            "deny",
            "Blocked aggressive Git object pruning (git gc --prune).",
        )

    # Check --no-verify on hook-invoking subcommands.
    if subcmd in ("commit", "push", "merge", "rebase", "am", "cherry-pick"):
        if any(t == "--no-verify" for t in sub_tokens):
            return (
                "force_ask",
                f"git {subcmd} --no-verify bypasses local Git hooks. Approve manually if intended.",
            )

    if subcmd == "commit":
        if has_commit_short_no_verify(sub_tokens):
            return (
                "force_ask",
                "git commit -n bypasses local Git hooks. Approve manually if intended.",
            )
        if any(t == "--amend" for t in sub_tokens):
            return (
                "force_ask",
                "git commit --amend rewrites commit history. Approve manually if intended.",
            )

    if subcmd == "push":
        is_force = any(
            t in ("-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror")
            or t.startswith("--force-with-lease=")
            or (not t.startswith("-") and t.startswith("+"))
            for t in sub_tokens
        )
        if is_force:
            # Check if any non-flag token targets a protected branch.
            non_flags = [t.lstrip("+") for t in sub_tokens if not t.startswith("-")]
            targets_protected = False
            for ref in non_flags:
                # Handle refspecs like HEAD:main or origin/main.
                parts = [p.lower() for p in re.split(r"[:/]", ref) if p]
                if any(p in PROTECTED_BRANCHES for p in parts):
                    targets_protected = True
                    break
            if targets_protected or "--mirror" in sub_tokens:
                return (
                    "deny",
                    "Blocked force push or mirror push targeting a protected branch.",
                )
            return (
                "force_ask",
                "Force pushing rewrites remote Git history. Approve manually if intended.",
            )
        if any(t in ("-d", "--delete") for t in sub_tokens):
            non_flags = [t.lower() for t in sub_tokens if not t.startswith("-")]
            if any(b in PROTECTED_BRANCHES for b in non_flags):
                return (
                    "deny",
                    "Blocked deleting a protected remote branch.",
                )

    if subcmd == "reset" and any(t == "--hard" for t in sub_tokens):
        return (
            "force_ask",
            "git reset --hard discards uncommitted work and rewrites HEAD. Approve manually if intended.",
        )

    if subcmd == "rebase":
        return (
            "force_ask",
            "git rebase rewrites commit history. Approve manually if intended.",
        )

    if subcmd == "update-ref":
        return (
            "force_ask",
            "git update-ref directly alters Git references. Approve manually if intended.",
        )

    return ("allow", None)


def check_run_command(args: dict[str, Any]) -> tuple[str, str | None]:
    cmd = args.get("CommandLine") or args.get("commandLine") or args.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ("allow", None)

    # 1. Protect Antigravity guard hooks and external audit logs.
    if PROTECTED_GUARD_PATH_RE.search(cmd):
        if WRITE_OR_DELETE_RE.search(cmd) or re.search(
            r"\b(?:python|python3|pwsh|powershell|node|cmd)\b", cmd, re.IGNORECASE
        ):
            return (
                "deny",
                "Blocked shell command targeting Antigravity guard hooks or external audit logs.",
            )
        return (
            "force_ask",
            "Command references Antigravity guard hooks or audit logs. Approve manually if intended.",
        )

    # 2. Guard against editing or deleting .git/hooks via shell.
    if GIT_HOOKS_PATH_RE.search(cmd) and WRITE_OR_DELETE_RE.search(cmd):
        return (
            "force_ask",
            "Command modifies or deletes files in .git/hooks/. Approve manually if intended.",
        )

    # 3. Guard against hook-bypass environment variables.
    if BYPASS_ENV_RE.search(cmd):
        return (
            "force_ask",
            "Command sets a Git hook override environment variable. Approve manually if intended.",
        )

    # 4. Guard against SQL audit-log or trigger tampering.
    if DB_AUDIT_TAMPER_RE.search(cmd):
        return (
            "force_ask",
            "Command appears to disable triggers or delete database audit records. Approve manually if intended.",
        )

    # 5. Inspect each shell segment for Git bypasses or history rewrites.
    best_decision = ("allow", None)
    priority = {"allow": 0, "force_ask": 1, "deny": 2}
    for segment in SHELL_SPLIT_RE.split(cmd):
        seg = segment.strip()
        if not seg:
            continue
        decision, reason = check_git_segment(seg)
        if priority[decision] > priority[best_decision[0]]:
            best_decision = (decision, reason)
            if decision == "deny":
                break

    return best_decision


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        # Fail safe to allow on malformed stdin rather than crashing with non-JSON.
        emit("allow")
        return

    tool_call = data.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    if tool_name == "run_command":
        decision, reason = check_run_command(args)
        emit(decision, reason)
        return

    if tool_name in FILE_EDIT_TOOLS:
        decision, reason = check_file_edit(args)
        emit(decision, reason)
        return

    emit("allow")


if __name__ == "__main__":
    main()
