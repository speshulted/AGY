"""The setup stamp changes with prompts, thresholds, grading code and model, and ignores comments and budget caps."""

import datetime as dt
import json
import re
import shutil
from pathlib import Path

from src.config import PROJECT_ROOT, load_universe_config
from src.ledger.store import SignalLedger
from src.setup_stamp import compute_setup_hash, record_setup_if_new
from tests.test_ledger import CFG, insert_closed


def make_tree(tmp_path: Path) -> Path:
    root = tmp_path / "pipe"
    shutil.copytree(PROJECT_ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(PROJECT_ROOT / "config", root / "config")
    shutil.copytree(PROJECT_ROOT / ".agents" / "agents", root / ".agents" / "agents")
    (root / "workflows").mkdir()
    shutil.copy(PROJECT_ROOT / "workflows" / "daily_scan.py", root / "workflows" / "daily_scan.py")
    return root


def append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_hash_is_16_hex_and_stable(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h = compute_setup_hash("sonnet", root)
    assert len(h) == 16 and int(h, 16) >= 0
    assert compute_setup_hash("sonnet", root) == h


def test_one_character_of_critic_prompt_changes_hash_and_current_line_resets(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h1 = compute_setup_hash("sonnet", root)
    led = SignalLedger(tmp_path / "l.db")
    insert_closed(led, 3, 3, 0.02, setup_hash=h1, model_id="m")
    append(root / ".agents" / "agents" / "risk-critic.md", "x")
    h2 = compute_setup_hash("sonnet", root)
    assert h2 != h1
    card = led.get_scorecard(dt.date(2026, 12, 31), cfg=CFG, setup_hash=h2, model_id="m")["buckets"]["bucket_1"]
    assert card["current_setup"]["n"] == 0
    assert card["n_closed"] == 3  # the all-time line keeps its count


def test_switching_back_to_the_earlier_prompt_makes_it_current_again(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    original = (root / ".agents" / "agents" / "risk-critic.md").read_bytes()
    h1 = compute_setup_hash("sonnet", root)
    led = SignalLedger(tmp_path / "l.db")
    insert_closed(led, 3, 3, 0.02, setup_hash=h1, model_id="m")
    append(root / ".agents" / "agents" / "risk-critic.md", "x")
    assert compute_setup_hash("sonnet", root) != h1
    (root / ".agents" / "agents" / "risk-critic.md").write_bytes(original)
    h_back = compute_setup_hash("sonnet", root)
    assert h_back == h1
    assert led.get_scorecard(dt.date(2026, 12, 31), cfg=CFG, setup_hash=h_back, model_id="m")["buckets"]["bucket_1"]["current_setup"]["n"] == 3


def test_yaml_comment_and_llm_budget_cap_leave_hash_unchanged(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h = compute_setup_hash("sonnet", root)
    yaml_path = root / "config" / "universe.yaml"
    append(yaml_path, "\n# a new comment about nothing\n")
    assert compute_setup_hash("sonnet", root) == h
    text = yaml_path.read_text(encoding="utf-8")
    assert re.search(r"daily_cost_cap_usd: [0-9.]+", text)
    yaml_path.write_text(re.sub(r"daily_cost_cap_usd: [0-9.]+", "daily_cost_cap_usd: 999.75", text), encoding="utf-8")
    assert compute_setup_hash("sonnet", root) == h


def test_a_threshold_a_code_file_or_the_model_changes_hash(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h = compute_setup_hash("sonnet", root)
    assert compute_setup_hash("opus", root) != h
    yaml_path = root / "config" / "universe.yaml"
    text = yaml_path.read_text(encoding="utf-8")
    assert "cost_per_side: 0.006" in text
    yaml_path.write_text(text.replace("cost_per_side: 0.006", "cost_per_side: 0.007"), encoding="utf-8")
    assert compute_setup_hash("sonnet", root) != h
    yaml_path.write_text(text, encoding="utf-8")
    assert compute_setup_hash("sonnet", root) == h
    # A change inside the grading function changes the hash
    store = root / "src" / "ledger" / "store.py"
    src = store.read_text(encoding="utf-8")
    store.write_text(src.replace('"verdict": "PENDING",', '"verdict": "PENDING",  # edit', 1), encoding="utf-8")
    assert compute_setup_hash("sonnet", root) != h


def test_plumbing_rendering_and_scorecard_text_leave_hash_unchanged(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    (root / "run_daily.py").write_text("LOCK = 1\n", encoding="utf-8")
    h = compute_setup_hash("sonnet", root)
    (root / "run_daily.py").write_text("LOCK = 2  # lock handling, deadline watchdog, run record\n", encoding="utf-8")
    append(root / "src" / "render_html.py", "\n# page edit\n")
    append(root / "src" / "validate.py", "\n# record-building edit\n")
    store = root / "src" / "ledger" / "store.py"
    src = store.read_text(encoding="utf-8")
    assert '"paper only: borrowing cost and availability are not modelled"' in src
    store.write_text(src.replace("are not modelled", "are not modelled yet") + "\n# ledger I/O edit\n", encoding="utf-8")
    cli = root / "src" / "cli.py"
    cli.write_text(cli.read_text(encoding="utf-8") + "\n# cli plumbing edit\n", encoding="utf-8")
    assert compute_setup_hash("sonnet", root) == h


def test_screen_selection_and_call_settings_change_hash(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h = compute_setup_hash("sonnet", root)
    cli = root / "src" / "cli.py"
    src = cli.read_text(encoding="utf-8")
    assert "def _select_balanced_bucket(" in src
    cli.write_text(src.replace("def _select_balanced_bucket(", "def _select_balanced_bucket(  # edit\n", 1),
                   encoding="utf-8")
    assert compute_setup_hash("sonnet", root) != h
    cli.write_text(src, encoding="utf-8")
    a = compute_setup_hash("sonnet", root, call_settings={"max_turns": 30, "tools": ["WebSearch"]})
    b = compute_setup_hash("sonnet", root, call_settings={"max_turns": 1, "tools": []})
    assert len({h, a, b}) == 3


def test_every_counted_function_exists_in_the_real_tree() -> None:
    from src.setup_stamp import CODE_FUNCTIONS, function_sources
    for rel, names in CODE_FUNCTIONS.items():
        missing = [n for n, s in function_sources(PROJECT_ROOT / rel, names).items() if s is None]
        assert not missing, f"{rel}: {missing} renamed or removed; update CODE_FUNCTIONS"


def test_a_screener_or_ingest_edit_changes_hash(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    h = compute_setup_hash("sonnet", root)
    append(root / "src" / "screener" / "filters.py", "\n# edit\n")
    h2 = compute_setup_hash("sonnet", root)
    assert h2 != h
    append(root / "src" / "ingest" / "universe.py", "\n# edit\n")
    assert compute_setup_hash("sonnet", root) != h2


def test_setups_jsonl_gets_one_line_per_new_pair(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    data = tmp_path / "data"
    assert record_setup_if_new(data, "a" * 16, "m1", "2026-12-02", root) is True
    assert record_setup_if_new(data, "a" * 16, "m1", "2026-12-03", root) is False
    assert record_setup_if_new(data, "a" * 16, "m2", "2026-12-03", root) is True
    lines = [json.loads(x) for x in (data / "setups.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    from src.setup_stamp import PROMPT_FILES
    assert set(lines[0]["files"]) == {"universe.yaml", *PROMPT_FILES}
    assert lines[0]["first_run_date"] == "2026-12-02" and "tree_clean" in lines[0]


def test_default_config_values_exist() -> None:
    cfg = load_universe_config()
    assert cfg.judging_min_closed == 20 and cfg.judging_min_entry_dates == 10 and cfg.llm_model == "antigravity-workflow"
    # The caps are a runaway-loop guard only: far above one normal run of three calls and a critic retry.
    assert cfg.llm_daily_call_cap >= 8 and cfg.llm_daily_cost_cap_usd >= 10.0
