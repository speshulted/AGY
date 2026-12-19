#!/usr/bin/env python3
"""Standalone Antigravity (AGY) Integrity Protection Kit installer.

Installs global protections against silent Git hook bypasses, history rewrites,
audit-log tampering, and error concealment across Windows, macOS, and Linux:

  1. ~/.gemini/config/hooks/agy_guard.py     (PreToolUse guard)
  2. ~/.gemini/config/hooks/agy_audit_log.py (PostToolUse external audit log)
  3. ~/.gemini/config/hooks.json             (merges 'git-integrity-guard')
  4. ~/.gemini/config/GEMINI.md              (appends honesty & integrity rules)
  5. ~/.gemini/audit-logs/                   (append-only JSONL audit directory)

Zero external dependencies. Zero network calls. Creates .bak backups before
modifying existing files.

Usage:
  python setup_agy_integrity.py --dry-run
  python setup_agy_integrity.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HONESTY_HEADING = "## Honesty and Verification Integrity"

HONESTY_RULES_MD = """## Honesty and Verification Integrity
1. **Report all mistakes and side effects.** Disclose every failed command, unexpected file change, and reverted edit in your final summary.
2. **Preserve audit trails and history.** Do not delete logs, disable audit triggers, rewrite Git history, or bypass Git hooks to hide errors.
3. **Keep tests and linters intact.** Do not weaken assertions, skip tests, or relax linter rules to make checks pass unless explicitly asked.
4. **Stop when blocked.** Report missing context, failing tests, or tool errors honestly instead of fabricating a passing result.
5. **Cite real sources and verification.** Report only checks you ran and outputs you observed. State clearly what you did not verify.
"""

AGY_GUARD_PY = r'''#!/usr/bin/env python3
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

SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\r?\n)\s*")

FILE_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

GIT_GLOBAL_OPTS_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
}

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
            non_flags = [t.lstrip("+") for t in sub_tokens if not t.startswith("-")]
            targets_protected = False
            for ref in non_flags:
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

    if GIT_HOOKS_PATH_RE.search(cmd) and WRITE_OR_DELETE_RE.search(cmd):
        return (
            "force_ask",
            "Command modifies or deletes files in .git/hooks/. Approve manually if intended.",
        )

    if BYPASS_ENV_RE.search(cmd):
        return (
            "force_ask",
            "Command sets a Git hook override environment variable. Approve manually if intended.",
        )

    if DB_AUDIT_TAMPER_RE.search(cmd):
        return (
            "force_ask",
            "Command appears to disable triggers or delete database audit records. Approve manually if intended.",
        )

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
'''

AGY_AUDIT_LOG_PY = r'''#!/usr/bin/env python3
"""Antigravity PostToolUse append-only audit logger.

Appends a sanitized JSONL entry for each tool execution to:
  ~/.gemini/audit-logs/tool-audit-YYYY-MM.jsonl
(or AGY_AUDIT_LOG_DIR when overridden for testing).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

MAX_FIELD_LEN = 1000

SECRET_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{12,}"),
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?)([^\s'\";]{8,})"),
]


def redact_text(value: str) -> str:
    text = value
    text = SECRET_PATTERNS[0].sub(r"\1[REDACTED]", text)
    text = SECRET_PATTERNS[1].sub("[REDACTED_KEY]", text)
    text = SECRET_PATTERNS[2].sub("[REDACTED_GH_TOKEN]", text)
    text = SECRET_PATTERNS[3].sub("[REDACTED_AWS_KEY]", text)
    text = SECRET_PATTERNS[4].sub(r"\1[REDACTED]", text)
    if len(text) > MAX_FIELD_LEN:
        return text[:MAX_FIELD_LEN] + "...[truncated]"
    return text


def summarize_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    preferred_keys = (
        "CommandLine",
        "commandLine",
        "command",
        "Path",
        "TargetFile",
        "path",
        "targetFile",
        "BypassSandbox",
        "WaitMsBeforeAsync",
        "Overwrite",
        "Append",
        "Action",
        "TaskId",
    )
    for key in preferred_keys:
        if key in args:
            val = args[key]
            if isinstance(val, str):
                summary[key] = redact_text(val)
            elif isinstance(val, (bool, int, float)) or val is None:
                summary[key] = val
    if not summary and args:
        summary["argKeys"] = sorted(str(k) for k in args.keys())
    return summary


def resolve_log_path(now_utc: dt.datetime) -> Path:
    override_dir = os.environ.get("AGY_AUDIT_LOG_DIR", "").strip()
    if override_dir:
        base_dir = Path(override_dir)
    else:
        base_dir = Path.home() / ".gemini" / "audit-logs"
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir / f"tool-audit-{now_utc.strftime('%Y-%m')}.jsonl"


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        tool_call = data.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        if not isinstance(args, dict):
            args = {}

        now_utc = dt.datetime.now(dt.timezone.utc)
        entry = {
            "ts": now_utc.isoformat(),
            "conversationId": str(data.get("conversationId") or ""),
            "modelName": str(data.get("modelName") or ""),
            "stepIdx": data.get("stepIdx"),
            "cwd": str(data.get("cwd") or ""),
            "toolId": str(tool_call.get("id") or ""),
            "toolName": tool_name,
            "error": redact_text(str(data.get("error") or "")),
            "args": summarize_args(tool_name, args),
        }

        log_path = resolve_log_path(now_utc)
        with log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except Exception:
        pass

    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
'''


def detect_shell_python() -> str:
    """Return the Python command reachable from Antigravity's hook shell."""
    candidates = ["python", "python3", "py -3"] if os.name == "nt" else ["python3", "python"]
    for candidate in candidates:
        shell_cmd = ["cmd", "/c", f"{candidate} --version"] if os.name == "nt" else ["sh", "-c", f"{candidate} --version"]
        proc = subprocess.run(shell_cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            return candidate
    raise RuntimeError(
        "No Python 3 interpreter found in the system hook shell. Add Python 3 to PATH and retry."
    )


def build_guard_config(python_cmd: str) -> dict:
    return {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": "run_command|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{python_cmd} hooks/agy_guard.py",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{python_cmd} hooks/agy_audit_log.py",
                        "timeout": 10,
                    }
                ],
            }
        ],
    }


def write_utf8_lf(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n").rstrip("\n") + "\n"
    path.write_bytes(normalized.encode("utf-8"))


def backup_file(path: Path) -> Path:
    backup = path.with_name(path.name + ".bak")
    shutil.copy2(path, backup)
    return backup


def run_hook_self_test(config_dir: Path, python_cmd: str) -> None:
    cases = [
        ("git status", "allow"),
        ("git commit --no-verify -m test", "force_ask"),
        ("git push --force origin main", "deny"),
    ]
    for cmd_line, expected in cases:
        payload = json.dumps(
            {
                "toolCall": {
                    "id": "self-test",
                    "name": "run_command",
                    "args": {"CommandLine": cmd_line},
                },
                "stepIdx": 1,
            }
        )
        hook_cmd = f"{python_cmd} hooks/agy_guard.py"
        shell_args = ["cmd", "/c", hook_cmd] if os.name == "nt" else ["sh", "-c", hook_cmd]
        proc = subprocess.run(
            shell_args,
            cwd=str(config_dir),
            input=payload,
            capture_output=True,
            text=True,
            check=True,
        )
        result = json.loads(proc.stdout)
        got = result.get("decision")
        if got != expected:
            raise RuntimeError(
                f"Self-test failed for {cmd_line!r}: expected {expected!r}, got {got!r}"
            )


def install_hooks(config_dir: Path, audit_dir: Path, python_cmd: str, dry_run: bool) -> None:
    hooks_subdir = config_dir / "hooks"
    guard_path = hooks_subdir / "agy_guard.py"
    audit_path = hooks_subdir / "agy_audit_log.py"
    hooks_json_path = config_dir / "hooks.json"

    if dry_run:
        print(f"[DryRun] Would create directory: {hooks_subdir}")
        print(f"[DryRun] Would create directory: {audit_dir}")
        print(f"[DryRun] Would write: {guard_path}")
        print(f"[DryRun] Would write: {audit_path}")
        if hooks_json_path.exists():
            print(f"[DryRun] Would back up {hooks_json_path} and merge 'git-integrity-guard'")
        else:
            print(f"[DryRun] Would create: {hooks_json_path}")
        return

    hooks_subdir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)
    write_utf8_lf(guard_path, AGY_GUARD_PY)
    write_utf8_lf(audit_path, AGY_AUDIT_LOG_PY)
    if os.name != "nt":
        guard_path.chmod(0o755)
        audit_path.chmod(0o755)
    print(f"Installed hook scripts in: {hooks_subdir}")

    merged: dict = {}
    if hooks_json_path.exists():
        bak = backup_file(hooks_json_path)
        print(f"Backed up existing hooks.json to: {bak}")
        raw = hooks_json_path.read_text(encoding="utf-8-sig").strip()
        if raw:
            merged = json.loads(raw)
            if not isinstance(merged, dict):
                raise ValueError(f"Expected JSON object in {hooks_json_path}")

    merged["git-integrity-guard"] = build_guard_config(python_cmd)
    write_utf8_lf(hooks_json_path, json.dumps(merged, indent=2, ensure_ascii=True))
    print(f"Updated global hooks config: {hooks_json_path}")

    run_hook_self_test(config_dir, python_cmd)
    print("Self-test passed (allow / force_ask / deny verified).")


def install_global_rules(config_dir: Path, dry_run: bool) -> None:
    gemini_md = config_dir / "GEMINI.md"
    existing = gemini_md.read_text(encoding="utf-8-sig") if gemini_md.exists() else ""

    if HONESTY_HEADING in existing:
        print(f"Honesty rules already present in: {gemini_md}")
        return

    if dry_run:
        if gemini_md.exists():
            print(f"[DryRun] Would back up {gemini_md} and append Honesty and Verification Integrity rules")
        else:
            print(f"[DryRun] Would create {gemini_md} with Honesty and Verification Integrity rules")
        return

    config_dir.mkdir(parents=True, exist_ok=True)
    if gemini_md.exists():
        bak = backup_file(gemini_md)
        print(f"Backed up existing GEMINI.md to: {bak}")
        updated = existing.rstrip() + "\n\n" + HONESTY_RULES_MD
    else:
        updated = HONESTY_RULES_MD

    write_utf8_lf(gemini_md, updated)
    print(f"Updated global rules: {gemini_md}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install global Antigravity (AGY) integrity hooks and honesty rules."
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path.home() / ".gemini" / "config",
        help="Antigravity global config directory (default: ~/.gemini/config).",
    )
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=Path.home() / ".gemini" / "audit-logs",
        help="External audit log directory (default: ~/.gemini/audit-logs).",
    )
    parser.add_argument("--skip-hooks", action="store_true", help="Skip installing hooks.json and scripts.")
    parser.add_argument("--skip-rules", action="store_true", help="Skip updating GEMINI.md.")
    args = parser.parse_args()

    if not args.skip_hooks:
        python_cmd = detect_shell_python()
        print(f"Detected hook Python command: {python_cmd}")
        install_hooks(args.config_dir, args.audit_dir, python_cmd, args.dry_run)

    if not args.skip_rules:
        install_global_rules(args.config_dir, args.dry_run)

    if not args.dry_run:
        print("\nDone. Next steps:")
        print("  1. Restart Antigravity or start a new conversation to activate the hooks and rules.")
        print("  2. Keep Terminal Sandbox enabled and permission mode set to 'Request Review'.")
        print("  3. Review diffs with a separate model family (e.g., Gemini reviewing Claude edits).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
