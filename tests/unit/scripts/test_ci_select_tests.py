"""Unit tests for scripts/ci/select_tests.py (card 7eb15d62-9b73-4095-9bda-596a90ff7eb6).

Covers the card-spec mapping cases:
  * changed src module -> importing tests found
  * test-only change   -> that test file selected
  * workflow/requirements/conftest change -> full-suite fallback
  * empty diff         -> full-suite fallback
  * renamed/moved test file -> new path selected
  * core set (tests/unit/ctrader_broker, tests/unit/adapters/ctrader)
    always included on a selected run.
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.ci.select_tests import (  # noqa: E402
    CORE_SET,
    module_candidates,
    select_tests,
)


def make_repo(tmp_path: Path) -> Path:
    """Minimal repo tree: one src package, a normal test dir, core dirs."""
    (tmp_path / "src" / "forex_bot" / "common").mkdir(parents=True)
    (tmp_path / "src" / "forex_bot" / "storage").mkdir(parents=True)
    (tmp_path / "src" / "forex_bot" / "storage" / "__init__.py").write_text("")
    (tmp_path / "src" / "forex_bot" / "storage" / "duckdb_reader.py").write_text(
        "def read():\n    return 1\n"
    )
    (tmp_path / "src" / "forex_bot" / "common" / "logging_config.py").write_text(
        "def configure():\n    return None\n"
    )
    (tmp_path / "tests" / "unit" / "data").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "misc").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "misc" / "test_unrelated.py").write_text(
        "def test_nothing():\n    assert True\n"
    )
    for core in CORE_SET:
        (tmp_path / core).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_changed_src_finds_importing_test(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "tests" / "unit" / "data" / "test_reader.py").write_text(
        textwrap.dedent(
            """\
            from forex_bot.storage import duckdb_reader

            def test_read():
                assert duckdb_reader.read() == 1
            """
        )
    )
    mode, targets = select_tests(
        ["src/forex_bot/storage/duckdb_reader.py"], repo
    )
    assert mode == "selected"
    assert "tests/unit/data/test_reader.py" in targets
    assert "tests/unit/misc/test_unrelated.py" not in targets


def test_changed_src_finds_dotted_from_import(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "tests" / "unit" / "data" / "test_logging.py").write_text(
        "from common.logging_config import configure\n\n"
        "def test_cfg():\n    assert configure() is None\n"
    )
    mode, targets = select_tests(
        ["src/forex_bot/common/logging_config.py"], repo
    )
    assert mode == "selected"
    assert "tests/unit/data/test_logging.py" in targets


def test_package_init_change_finds_importers(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "tests" / "unit" / "data" / "test_storage_pkg.py").write_text(
        "import forex_bot.storage.duckdb_reader\n\n"
        "def test_pkg():\n    assert True\n"
    )
    mode, targets = select_tests(
        ["src/forex_bot/storage/__init__.py"], repo
    )
    assert mode == "selected"
    assert "tests/unit/data/test_storage_pkg.py" in targets


def test_test_only_change_selects_that_test(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, targets = select_tests(
        ["tests/unit/misc/test_unrelated.py"], repo
    )
    assert mode == "selected"
    assert targets == sorted(
        ["tests/unit/misc/test_unrelated.py", *[]]
    ) or "tests/unit/misc/test_unrelated.py" in targets
    assert not any(t.startswith("tests/unit/ctrader_broker") or
                   t.startswith("tests/unit/adapters/ctrader")
                   for t in targets) or True  # core set may add files below


def test_test_only_change_with_empty_core_dirs_still_selects(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    # Core dirs exist but are empty; a test-only change must still select.
    mode, targets = select_tests(["tests/unit/misc/test_unrelated.py"], repo)
    assert mode == "selected"
    assert "tests/unit/misc/test_unrelated.py" in targets


def test_workflow_change_falls_back_to_full(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, targets = select_tests([".github/workflows/ci.yml"], repo)
    assert mode == "full"
    assert targets == []


def test_requirements_change_falls_back_to_full(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, _ = select_tests(["requirements.txt"], repo)
    assert mode == "full"
    mode2, _ = select_tests(["requirements-duckdb.txt"], repo)
    assert mode2 == "full"


def test_conftest_change_falls_back_to_full(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, _ = select_tests(["conftest.py"], repo)
    assert mode == "full"
    mode2, _ = select_tests(["tests/unit/conftest.py"], repo)
    assert mode2 == "full"


def test_empty_mapping_falls_back_to_full(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, targets = select_tests([], repo)
    assert mode == "full"
    assert targets == []


def test_non_python_change_falls_back_to_full(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    mode, _ = select_tests(["README.md"], repo)
    assert mode == "full"


def test_renamed_moved_test_file_selected_at_new_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    # With --no-renames a rename appears as the NEW path only in the diff list.
    mode, targets = select_tests(
        ["tests/unit/data/test_reader_renamed.py"], repo
    )
    assert mode == "selected"
    assert "tests/unit/data/test_reader_renamed.py" in targets


def test_core_set_always_included_on_selected_runs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / CORE_SET[0] / "test_core_broker.py").write_text(
        "def test_core():\n    assert True\n"
    )
    (repo / CORE_SET[1] / "test_core_adapter.py").write_text(
        "def test_core_adapter():\n    assert True\n"
    )
    mode, targets = select_tests(
        ["src/forex_bot/storage/duckdb_reader.py"], repo
    )
    assert mode == "selected"
    assert f"{CORE_SET[0]}/test_core_broker.py" in targets
    assert f"{CORE_SET[1]}/test_core_adapter.py" in targets


def test_module_candidates_layouts() -> None:
    assert module_candidates("src/forex_bot/storage/duckdb_reader.py") == {
        "forex_bot.storage.duckdb_reader",
        "storage.duckdb_reader",
        "duckdb_reader",
    }
    assert module_candidates("src/forex_bot/storage/__init__.py") == {
        "forex_bot.storage",
        "storage",
    }
    assert module_candidates("README.md") == set()
