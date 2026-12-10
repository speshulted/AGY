"""Suite-wide isolation guard: no test may touch the real pipeline/data or pipeline/reports.

Snapshots every file's size and modified time under both folders before the first test and compares after the
last one, so a write from any test (not only the loop test) fails the run. A real scheduled run during a test
session would also trip it; rerun the suite after it.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

PIPE = Path(__file__).resolve().parents[1]
GUARDED = (PIPE / "data", PIPE / "reports")


def _snapshot() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for root in GUARDED:
        if root.exists():
            for p in sorted(root.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    st = p.stat()
                    out[str(p)] = (st.st_size, st.st_mtime_ns)
    return out


@pytest.fixture(scope="session", autouse=True)
def real_data_untouched():
    before = _snapshot()
    yield
    after = _snapshot()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, f"tests changed real pipeline files: {changed[:5]}"


@pytest.fixture(autouse=True)
def test_sec_contact(monkeypatch):
    """A test SEC contact, so ingest's contact check passes without reading the real .env value (.env loads with
    override=False, so this value wins). Tests of the missing-contact path delete it themselves."""
    monkeypatch.setenv("SEC_USER_AGENT", "EquityPulseTests tests@example.invalid")


# Tests ported from the colleague fork that drive its Claude Code runner (`run_daily.py`). That runner is not part of
# this repo (workflows/daily_scan.py runs the stages here), so those tests are skipped; the src/ tests in the same
# files still run.
_RUNNER_MARKERS = re.compile(r"\brd\.|\brun_daily\b|\bEnv\(|\benv\.run\(|\bw\.run\(")


def pytest_collection_modifyitems(config, items):
    if (PIPE / "run_daily.py").exists():
        return
    skip = pytest.mark.skip(reason="needs the colleague fork's run_daily.py runner (not used in this repo)")
    for item in items:
        fn = getattr(item, "function", None)
        if fn is None:
            continue
        try:
            src = inspect.getsource(fn)
        except (OSError, TypeError):
            continue
        body = src.split("\n", 1)[1] if "\n" in src else ""
        if _RUNNER_MARKERS.search(body):
            item.add_marker(skip)
