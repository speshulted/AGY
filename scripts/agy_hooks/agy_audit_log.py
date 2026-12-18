#!/usr/bin/env python3
"""Antigravity PostToolUse append-only audit logger.

Appends a sanitized JSONL entry for each tool execution to:
  %USERPROFILE%\\.gemini\\audit-logs\\tool-audit-YYYY-MM.jsonl
(or AGY_AUDIT_LOG_DIR when overridden for testing).

Because this log lives outside the workspace, the Terminal Sandbox prevents
workspace commands from deleting or modifying it.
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
        # Never break tool output if audit logging encounters an I/O issue.
        pass

    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
