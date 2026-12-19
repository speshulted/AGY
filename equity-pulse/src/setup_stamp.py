"""Setup stamp: a short hash of only what changes which picks are made or how they are graded.

Counted: the prompts, universe.yaml (thresholds, grading and judging keys; not the llm budget block), the
screen code and the data it scores on (src/screener, src/ingest, src/enrich.py), the screen-selection and
grading functions named in CODE_FUNCTIONS, the model alias, and the analyst call settings the driver passes
in (tools, turns, flags). Not counted: lock handling, deadline and watchdog plumbing, page rendering, the run
record, the scorecard wording. A new hash restarts the "current setup" count without resetting the ledger.
Standard library plus yaml.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

from src.config import PROJECT_ROOT

# The agent instructions that shape picks: the three role specs and the workflow that briefs them (its prompt text).
PROMPT_FILES = (
    ".agents/agents/catalyst-swing-analyst.md",
    ".agents/agents/forensic-fundamental-analyst.md",
    ".agents/agents/etf-macro-analyst.md",
    ".agents/agents/risk-critic.md",
    "workflows/daily_scan.py",
)
ROLE_PROMPTS = {
    "catalyst": ".agents/agents/catalyst-swing-analyst.md",
    "forensic": ".agents/agents/forensic-fundamental-analyst.md",
    "etf": ".agents/agents/etf-macro-analyst.md",
    "critic": ".agents/agents/risk-critic.md",
}
# Whole files: the screen and the data it scores on (an ingest fix such as runway cash changes which picks fire).
CODE_FILES = ("src/enrich.py",)
CODE_GLOBS = ("src/screener/*.py", "src/ingest/*.py")
# Only these functions of mixed files: screen selection (cli.py) and grading (store.py). Everything else in
# those files (CLI plumbing, ledger I/O, scorecard text) can change without restarting the count.
CODE_FUNCTIONS: dict[str, tuple[str, ...]] = {
    "src/cli.py": ("_select_balanced_bucket", "cmd_screen"),
    "src/ledger/store.py": (
        "evaluate_signal", "cost_per_side_for", "_split_scale", "_adj", "_dollar_volume", "horizon_for",
        "_open_of", "_trading_days_between", "is_on_cooldown", "judge_reading",
    ),
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _config_json(root: Path) -> bytes:
    raw = yaml.safe_load((root / "config" / "universe.yaml").read_text(encoding="utf-8")) or {}
    raw.pop("llm", None)  # budget caps and the model alias key do not count
    return json.dumps(raw, sort_keys=True).encode("utf-8")


def _code_paths(root: Path) -> list[Path]:
    paths = [root / p for p in CODE_FILES if (root / p).exists()]
    for pattern in CODE_GLOBS:
        paths.extend(sorted((root / pattern.split("/*")[0]).glob("*.py")))
    return paths


def function_sources(path: Path, names: tuple[str, ...]) -> dict[str, str | None]:
    """Source text of each named function or method in one file (None when it is not there), read with ast."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    found: dict[str, str | None] = {n: None for n in names}
    if text:
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in found:
                if found[node.name] is None:
                    found[node.name] = ast.get_source_segment(text, node)
    return found


def compute_setup_hash(model_alias: str, root: Path = PROJECT_ROOT, call_settings: Any = None) -> str:
    """First 16 hex characters of SHA-256 over config (no llm block), prompts, screen/grading code, model alias
    and the analyst call settings (any JSON-able value the driver passes: tools, max turns, flags)."""
    h = hashlib.sha256()
    h.update(_config_json(root))
    for name in PROMPT_FILES:
        h.update(b"\0prompt\0")
        h.update((root / name).read_bytes())
    for path in _code_paths(root):
        h.update(b"\0code\0")
        h.update(path.read_bytes())
    for rel, names in CODE_FUNCTIONS.items():
        for name, src in function_sources(root / rel, names).items():
            h.update(f"\0func\0{rel}:{name}\0".encode("utf-8"))
            h.update((src if src is not None else "missing").encode("utf-8"))
    h.update(b"\0model\0")
    h.update(model_alias.encode("utf-8"))
    if call_settings is not None:
        h.update(b"\0calls\0")
        h.update(json.dumps(call_settings, sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()[:16]


def prompt_sha(role: str, root: Path = PROJECT_ROOT) -> str:
    """First 16 hex characters of SHA-256 of one role's prompt file."""
    return _sha256((root / ROLE_PROMPTS.get(role, f".agents/agents/{role}.md")).read_bytes())[:16]


def _git(args: list[str], cwd: Path) -> str | None:
    try:
        res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def record_setup_if_new(
    data_dir: Path,
    setup_hash: str,
    model_id: str,
    run_date: str,
    root: Path = PROJECT_ROOT,
) -> bool:
    """Append one line to data/setups.jsonl the first time this (setup_hash, model_id) pair records a signal."""
    path = Path(data_dir) / "setups.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("setup_hash") == setup_hash and row.get("model_id") == model_id:
                return False
    repo = root.parent
    commit = _git(["rev-parse", "HEAD"], repo) or ""
    porcelain = _git(["status", "--porcelain", "--", root.name], repo)
    entry: dict[str, Any] = {
        "setup_hash": setup_hash,
        "model_id": model_id,
        "first_run_date": run_date,
        "git_commit": commit,
        "tree_clean": porcelain == "",
        "files": {
            "universe.yaml": _sha256((root / "config" / "universe.yaml").read_bytes()),
            **{name: _sha256((root / name).read_bytes()) for name in PROMPT_FILES},
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return True
