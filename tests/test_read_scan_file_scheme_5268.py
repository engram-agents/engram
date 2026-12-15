"""#5268: the scan counts a connect read-only only when its database argument starts with ``file:``.

SQLite applies URI parameters only to a name that starts with the exact text ``file:``. Any other
name, even with ``uri=True``, is a plain file name and opens read-write. Before this change
``tools/engramd_read_scan.py::_is_read_only_arg`` looked only at the literal TAIL, so a plain name
ending in a literal ``?mode=ro`` counted as read-only.

CONTRACT: a connect is read-only to the scan only if (1) the LEFTMOST literal text of the database
argument starts with ``file:`` (lower case) and (2) the existing tail test passes. A head that is not
a literal (a name, a call, a ternary, an f-string starting with a computed part) proves nothing and
is NOT read-only. A computed MIDDLE between a literal ``file:`` and a literal ``?mode=ro`` stays
read-only: that is the documented #4171 path-quoting limit.

Red on the old tool: c1, c4, c5b, c5c, c6, c7a, c8, c12 and the control c10. The rest pin behaviour
that must not change.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "engramd_read_scan.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load("engramd_read_scan_5268", TOOL_PATH)


def _ro(tool, source: str) -> bool:
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call)
    return tool._is_read_only_arg(call)


def test_c1_plain_name_with_mode_ro_is_not_read_only(tool):
    """The bug: a name without ``file:`` opens read-write (measured, SQLite 3.45.1)."""
    assert _ro(tool, 'sqlite3.connect("x.db?mode=ro", uri=True)') is False


def test_c2_file_scheme_literal_is_read_only(tool):
    assert _ro(tool, 'sqlite3.connect("file:x.db?mode=ro", uri=True)') is True


def test_c3_fstring_file_head_computed_middle_literal_tail_is_read_only(tool):
    """The #4171 limit: a computed middle stays read-only to the scan."""
    assert _ro(tool, 'sqlite3.connect(f"file:{p}?mode=ro", uri=True)') is True


def test_c4_fstring_with_computed_head_is_not_read_only(tool):
    assert _ro(tool, 'sqlite3.connect(f"{p}?mode=ro", uri=True)') is False
    assert _ro(tool, 'sqlite3.connect(f"{s}file:x?mode=ro", uri=True)') is False


def test_c5a_concat_with_file_head_is_read_only(tool):
    assert _ro(tool, 'sqlite3.connect("file:" + p + "?mode=ro", uri=True)') is True


def test_c5b_concat_with_computed_head_is_not_read_only(tool):
    assert _ro(tool, 'sqlite3.connect(p + "?mode=ro", uri=True)') is False


def test_c5c_concat_of_two_plain_literals_is_not_read_only(tool):
    assert _ro(tool, 'sqlite3.connect("x.db" + "?mode=ro", uri=True)') is False


def test_c6_ternary_head_is_not_read_only(tool):
    assert _ro(tool, 'sqlite3.connect(("file:a" if c else "b") + "?mode=ro", uri=True)') is False
    assert _ro(tool, 'sqlite3.connect("file:a?mode=ro" if c else "b?mode=ro", uri=True)') is False


def test_c7a_keyword_database_plain_name_is_not_read_only(tool):
    assert _ro(tool, 'sqlite3.connect(database="x.db?mode=ro", uri=True)') is False


def test_c7b_keyword_database_file_scheme_is_read_only(tool):
    assert _ro(tool, 'sqlite3.connect(database="file:x.db?mode=ro", uri=True)') is True


@pytest.mark.parametrize("name", ["FILE:x.db?mode=ro", "File:x.db?mode=ro"])
def test_c8_upper_case_scheme_is_not_read_only(tool, name):
    """MEASURED (SQLite 3.45.1, this venv, scratch dir): ``FILE:x.db?mode=ro`` and
    ``File:x.db?mode=ro`` with uri=True are NOT treated as URIs: a CREATE TABLE succeeds and a file
    literally named ``FILE:x.db?mode=ro`` appears. Only the exact lower-case ``file:`` applies the
    query. Red on the old tool. The scan stays on the safe side whatever a build does."""
    assert _ro(tool, f"sqlite3.connect({name!r}, uri=True)") is False


def test_c9_uri_true_and_a_question_mark_are_still_required(tool):
    assert _ro(tool, 'sqlite3.connect("file:x.db?mode=ro")') is False
    assert _ro(tool, 'sqlite3.connect("file:x.db?mode=ro", uri=False)') is False
    assert _ro(tool, 'sqlite3.connect("file:x.db&mode=ro", uri=True)') is False


def test_c10_control_the_head_alone_decides_the_verdict(tool):
    """Same tail text, same flag; only the head differs and the verdict flips."""
    tail = "x.db?mode=ro"
    assert _ro(tool, f'sqlite3.connect("{tail}", uri=True)') is False
    assert _ro(tool, f'sqlite3.connect("file:{tail}", uri=True)') is True
    assert _ro(tool, f'sqlite3.connect(f"{{p}}{tail}", uri=True)') is False
    assert _ro(tool, f'sqlite3.connect(f"file:{{p}}{tail}", uri=True)') is True


@pytest.mark.parametrize("name", [
    "x.dbfile:?mode=ro", "a file:b?mode=ro", " file:x.db?mode=ro",
    "file.db?mode=ro", "filesystem.db?mode=ro", "files:x.db?mode=ro", "file?mode=ro",
])
def test_c12_file_text_that_is_not_the_start_is_not_read_only(tool, name):
    """The head must START with ``file:``, colon included. A literal that merely contains the text,
    has a space or a prefix before it, or begins with the letters ``file`` and then anything but the
    colon, is a plain name to SQLite and opens read-write (measured by the colleague read on SQLite
    3.49.1: each of the last four wrote a plain file). A substring test, a prefix test with the
    colon dropped, or a one-letter prefix stays green on every other cell; only these rows turn
    them red."""
    assert _ro(tool, f"sqlite3.connect({name!r}, uri=True)") is False
    assert _ro(tool, f"sqlite3.connect(f{name!r}, uri=True)") is False
    assert _ro(tool, f"sqlite3.connect({name!r} + '', uri=True)") is False


def test_c14_an_empty_fstring_has_no_head_and_is_not_read_only(tool):
    """``f""`` has no first piece: the head is None and the scan must not raise. Mutation: drop the
    ``node.values`` guard in ``_literal_head`` -> IndexError."""
    assert _ro(tool, 'sqlite3.connect(f"", uri=True)') is False


def test_c13_a_call_built_head_is_not_read_only_on_purpose(tool):
    """A head produced by a call (a path object's as_uri) is not provable to the scan, so it is
    NOT read-only even though the call always yields a ``file:`` URI at run time. Pinned so the
    choice is deliberate: such a connect needs an ``ro_connect_openers`` entry."""
    assert _ro(tool, 'sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)') is False
    assert _ro(tool, 'sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True)') is False


def test_c11_the_real_tree_still_passes_the_drift_check(tool):
    """The r12-style invariant on the real tree: committed templates equal a fresh scan."""
    cfg = REPO_ROOT / "tools" / "engramd_read_scan.config.json"
    committed = REPO_ROOT / "src" / "engram" / "engramd_read_templates.json"
    rc = tool.main(["--package", str(REPO_ROOT / "src" / "engram"),
                    "--config", str(cfg), "--check", str(committed)])
    assert rc == 0
