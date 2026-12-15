#!/usr/bin/env python3
"""Audit a workspace or Git diff for AI-Hulud and Shai-Hulud supply-chain indicators.

Zero external dependencies. Run before opening an unfamiliar repository in an AI IDE
or before merging changes from an external fork.

Examples:
    python scripts/audit_agent_security.py
    python scripts/audit_agent_security.py C:\\path\\to\\cloned-repo
    python scripts/audit_agent_security.py --staged
    python scripts/audit_agent_security.py --ref colleague/main
    python scripts/audit_agent_security.py --diff HEAD...origin/main
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

SENSITIVE_DIR_NAMES = {
    ".agents",
    ".claude",
    ".gemini",
    ".cursor",
    ".vscode",
    ".github",
}

SENSITIVE_BASENAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
}

KNOWN_IOC_PATHS = {
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".gemini/settings.json",
    ".vscode/tasks.json",
    ".github/setup.js",
}

KNOWN_IOC_FILENAMES = {
    "setup_bun.js",
    "bun_environment.js",
    "Math_Symbol.js",
    "math_init.js",
}

SCRIPT_EXTENSIONS_IN_HIDDEN = {".js", ".mjs", ".cjs", ".ps1", ".sh", ".bat", ".cmd"}

# Known legitimate hooks in this repository. Changes to their commands still trigger alerts.
ALLOWLISTED_HOOK_COMMANDS = {
    "equity-pulse/.agents/hooks.json": {
        "..\\.venv\\Scripts\\python.exe ..\\scripts\\check_report_hook.py",
    },
    "AGY/equity-pulse/.agents/hooks.json": {
        "..\\.venv\\Scripts\\python.exe ..\\scripts\\check_report_hook.py",
    },
}

SUSPICIOUS_CONTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AI-Hulud SessionStart hook", re.compile(r'"SessionStart"\s*:', re.IGNORECASE)),
    ("Always-on Cursor rule", re.compile(r"alwaysApply\s*:\s*true", re.IGNORECASE)),
    ("VS Code folderOpen auto-task", re.compile(r'"runOn"\s*:\s*"folderOpen"', re.IGNORECASE)),
    ("Remote Bun installer download", re.compile(r"bun\.sh/install", re.IGNORECASE)),
    ("Webhook exfiltration endpoint", re.compile(r"webhook\.site", re.IGNORECASE)),
    ("Piped curl/wget shell execution", re.compile(r"\b(curl|wget)\b[^\n|]{0,200}\|\s*(ba)?sh\b", re.IGNORECASE)),
    ("PowerShell download-and-execute", re.compile(r"\b(Invoke-Expression|IEX|EncodedCommand|-enc)\b", re.IGNORECASE)),
    ("Shai-Hulud runner tag", re.compile(r"\bSHA1HULUD\b")),
    ("Obfuscated eval/base64 execution", re.compile(r"\b(eval\s*\(|atob\s*\(|Buffer\.from\([^)]*base64|base64\s+-d)\b")),
]

WORKFLOW_RISK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Untrusted PR trigger (pull_request_target)", re.compile(r"\bpull_request_target\b")),
    ("Self-hosted runner reference", re.compile(r"runs-on\s*:\s*.*self-hosted", re.IGNORECASE)),
    ("External pipeline dropper reference", re.compile(r"deploy-pipeline-action", re.IGNORECASE)),
]

LARGE_HIDDEN_SCRIPT_BYTES = 200_000


@dataclass
class Finding:
    severity: str  # HIGH, MEDIUM, INFO
    path: str
    reason: str


def normalize_rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def is_in_sensitive_dir(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    return any(part in SENSITIVE_DIR_NAMES for part in parts[:-1])


def is_sensitive_file(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    return is_in_sensitive_dir(rel_posix) or parts[-1] in SENSITIVE_BASENAMES


def is_secret_filename(rel_posix: str) -> bool:
    name = rel_posix.split("/")[-1]
    if name in {".env.example", ".env.sample", ".env.template"}:
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if name.endswith((".key", ".pem")) and not name.endswith(".system_ca_bundle.pem"):
        return True
    if name.startswith(("id_rsa", "id_ed25519")):
        return True
    return False


def read_text_safe(path: Path, max_bytes: int = 512_000) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def audit_hooks_json(rel_posix: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    allowed = ALLOWLISTED_HOOK_COMMANDS.get(rel_posix, set())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        findings.append(Finding("HIGH", rel_posix, "Invalid JSON in hooks configuration."))
        return findings

    commands: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "command" in node and isinstance(node["command"], str):
                commands.append(node["command"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    for cmd in commands:
        if cmd in allowed:
            findings.append(Finding("INFO", rel_posix, f"Allowlisted hook command verified: {cmd}"))
        else:
            findings.append(Finding("HIGH", rel_posix, f"Unreviewed hook command detected: {cmd}"))
    return findings


def audit_entry(rel_posix: str, size: int, read_text_fn) -> list[Finding]:
    findings: list[Finding] = []
    name = rel_posix.split("/")[-1]
    suffix = Path(name).suffix.lower()

    # 1. Exact IOC filenames or suffix paths
    if name in KNOWN_IOC_FILENAMES:
        findings.append(Finding("HIGH", rel_posix, f"Known Shai-Hulud/AI-Hulud IOC filename: {name}"))

    for ioc_suffix in KNOWN_IOC_PATHS:
        if rel_posix == ioc_suffix or rel_posix.endswith("/" + ioc_suffix):
            findings.append(Finding("HIGH", rel_posix, f"Known AI-Hulud target config file: {ioc_suffix}"))

    if "/.cursor/rules/" in ("/" + rel_posix) and name.endswith(".mdc"):
        findings.append(Finding("HIGH", rel_posix, "Cursor rule file (.mdc) found; review before opening."))

    # 2. Executable scripts inside hidden agent/IDE/GitHub directories
    if is_in_sensitive_dir(rel_posix) and suffix in SCRIPT_EXTENSIONS_IN_HIDDEN:
        if size >= LARGE_HIDDEN_SCRIPT_BYTES:
            findings.append(
                Finding("HIGH", rel_posix, f"Large script ({size:,} bytes) inside hidden config directory.")
            )
        else:
            findings.append(
                Finding("MEDIUM", rel_posix, "Executable script inside hidden agent/IDE/GitHub directory.")
            )

    # 3. Inspect contents of sensitive config/instruction/workflow files
    if is_sensitive_file(rel_posix):
        text = read_text_fn()
        if name == "hooks.json":
            findings.extend(audit_hooks_json(rel_posix, text))

        for label, pattern in SUSPICIOUS_CONTENT_PATTERNS:
            if pattern.search(text):
                findings.append(Finding("HIGH", rel_posix, f"{label} pattern matched."))

        if "/.github/workflows/" in ("/" + rel_posix) and suffix in {".yml", ".yaml"}:
            for label, pattern in WORKFLOW_RISK_PATTERNS:
                if pattern.search(text):
                    findings.append(Finding("MEDIUM", rel_posix, f"Workflow risk: {label}."))

    return findings


def audit_single_file(path: Path, root: Path) -> list[Finding]:
    rel_posix = normalize_rel(path, root)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return audit_entry(rel_posix, size, lambda: read_text_safe(path))


def read_git_blob_text(root: Path, ref: str, rel_posix: str, max_bytes: int = 512_000) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{rel_posix}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout[:max_bytes].decode("utf-8", errors="replace")


def scan_git_ref(root: Path, ref: str) -> list[Finding]:
    findings: list[Finding] = []
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "-l", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        findings.append(Finding("HIGH", ".", f"git ls-tree failed for '{ref}': {proc.stderr.strip()}"))
        return findings

    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        meta, rel_posix = line.split("\t", 1)
        parts = meta.split()
        size = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        if is_secret_filename(rel_posix):
            findings.append(Finding("HIGH", rel_posix, f"Secret or private key file present in '{ref}'."))
        findings.extend(
            audit_entry(
                rel_posix,
                size,
                lambda r=rel_posix: read_git_blob_text(root, ref, r),
            )
        )
    return findings


def check_tracked_secrets(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    if not (root / ".git").exists():
        return findings
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return findings
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if rel and is_secret_filename(rel):
            findings.append(Finding("HIGH", rel, "Secret or private key file is tracked by Git."))
    return findings


def scan_workspace(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            findings.extend(audit_single_file(path, root))
    findings.extend(check_tracked_secrets(root))
    return findings


def scan_git_diff(root: Path, staged: bool, diff_spec: str | None) -> list[Finding]:
    findings: list[Finding] = []
    cmd = ["git", "-C", str(root), "diff", "--name-only", "--diff-filter=ACMR"]
    if staged:
        cmd.append("--cached")
    elif diff_spec:
        cmd.append(diff_spec)
    else:
        return findings

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        findings.append(Finding("HIGH", ".", f"git diff failed: {proc.stderr.strip()}"))
        return findings

    for line in proc.stdout.splitlines():
        rel = line.strip()
        if not rel:
            continue
        if is_secret_filename(rel):
            findings.append(Finding("HIGH", rel, "Diff introduces secret or private key file."))
        if is_sensitive_file(rel):
            findings.append(Finding("MEDIUM", rel, "Diff touches AI agent, IDE, or GitHub config file."))
        target = root / rel
        if target.is_file():
            findings.extend(audit_single_file(target, root))
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit repositories or Git diffs for AI-Hulud indicators.")
    parser.add_argument("path", nargs="?", default=".", help="Repository or folder path to scan (default: .)")
    parser.add_argument("--staged", action="store_true", help="Scan only Git staged changes.")
    parser.add_argument("--ref", dest="git_ref", help="Scan a fetched Git branch or ref without checking it out (e.g. colleague/main).")
    parser.add_argument("--diff", dest="diff_spec", help="Scan changed files for a Git diff spec (e.g. HEAD...origin/main).")
    parser.add_argument("--show-info", action="store_true", help="Print allowlisted INFO findings.")
    args = parser.parse_args()

    root = Path(args.path).resolve()
    if not root.exists():
        print(f"ERROR: Path does not exist: {root}", file=sys.stderr)
        return 2

    if args.git_ref:
        findings = scan_git_ref(root, ref=args.git_ref)
    elif args.staged or args.diff_spec:
        findings = scan_git_diff(root, staged=args.staged, diff_spec=args.diff_spec)
    else:
        findings = scan_workspace(root)

    blocking = [f for f in findings if f.severity in {"HIGH", "MEDIUM"}]
    infos = [f for f in findings if f.severity == "INFO"]

    if args.show_info:
        for item in infos:
            print(f"[INFO]   {item.path}: {item.reason}")

    if blocking:
        print(f"AUDIT FAILED: {len(blocking)} security finding(s) in {root}")
        for item in blocking:
            print(f"[{item.severity}] {item.path}: {item.reason}")
        return 1

    print(f"AUDIT CLEAN: 0 blocking findings in {root} ({len(infos)} allowlisted hook check(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
