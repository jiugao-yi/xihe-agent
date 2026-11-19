"""L1 tests for search_files — a single-file target must search that file
instead of silently returning nothing (rglob only walks directories)."""
import json

import pytest

from tools import file_tools


@pytest.fixture(autouse=True)
def clean_read_tracker(monkeypatch):
    monkeypatch.setattr(file_tools, "_read_tracker", {})


def _search(**kwargs) -> dict:
    return json.loads(file_tools._search_files(kwargs))


def test_content_search_single_file(tmp_path):
    f = tmp_path / "session.py"
    f.write_text("def save_turn_timing():\n    pass\n\nCREATE TABLE t;\n", encoding="utf-8")

    r = _search(pattern="CREATE TABLE|def save", path=str(f))

    assert r["total"] == 2
    assert r["results"][0]["path"] == "session.py"
    assert r["results"][0]["line"] == 1
    assert "context" in r["results"][0]


def test_content_search_single_file_bypasses_include_filter(tmp_path):
    # .log is not in the default include list — an explicitly named file is
    # still searched (naming a file is explicit intent).
    f = tmp_path / "run.log"
    f.write_text("alpha\nbeta ALPHA\n", encoding="utf-8")

    r = _search(pattern="alpha", path=str(f))

    assert r["total"] == 2


def test_files_only_single_file(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("needle here\n", encoding="utf-8")

    r = _search(pattern="needle", path=str(f), output_mode="files_only")

    assert r["results"] == [{"path": "a.py"}]


def test_count_single_file(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x\nneedle\nneedle\n", encoding="utf-8")

    r = _search(pattern="needle", path=str(f), output_mode="count")

    assert r["counts"] == {"a.py": 2}


def test_filename_search_single_file(tmp_path):
    f = tmp_path / "session.py"
    f.write_text("x\n", encoding="utf-8")

    r = _search(pattern="*.py", path=str(f), **{"type": "filename"})
    assert r["results"] == [{"path": "session.py", "type": "file"}]

    r2 = _search(pattern="*.md", path=str(f), **{"type": "filename"})
    assert r2["results"] == []


def test_directory_search_unchanged(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("needle too\n", encoding="utf-8")

    r = _search(pattern="needle", path=str(tmp_path))

    assert r["total"] == 2
    assert {item["match"] for item in r["results"]} == {"needle", "needle too"}
