"""Contract cells: the touched-test selection follows `forum.X` imports (part of #5546).

The fault: the forum tests import through the package (`from forum.db import x`,
`from forum import server`).  Layer 1 kept only the first part of the dotted name,
`forum`, which is no module stem, so the forum import graph was empty and a change
to `src/forum/db.py` selected 2 of the 53 forum tests that import it.

The contract: a graph over the source files of the `forum` package, keyed by
repo-relative path.  A dotted name resolves to files the way Python loads it (the
package `__init__.py` files on the way, then the module).  Relative imports inside the
package count at every level.  Edges are followed transitively.  Selection only grows.

  F1  `from forum.db import f`, the test never spells `db.py`: selected for db.py.
  F2  the other forms: `from forum import db` (one line, in parentheses over several
      lines), `import forum.db`, `import forum.db as d`, inside a function.
  F3  control: a test that imports only `forum.render` is not selected for db.py; it is
      once render imports db (absolute, relative `.db`, relative `from . import db`).
  F4  the sub-package: `from forum.coordination.store import x` and
      `from forum.coordination import store`; a change to store.py selects both, and a
      change to coordination/__init__.py selects them too.
  F5  `coordination/__init__.py` re-exports `S` by `from .store import S`; a test with
      `from forum.coordination import S` is selected for store.py.
  F6  two dots: `coordination/dm.py` has `from ..db import x`.
  F7  the same stem in the package and in the sub-package: each change selects only
      its own importers.
  F8  through a helper of src/forum/tests; `forum.tests.x` still loads the package.
  F9  a cycle ends; a file with a syntax error does not crash the selection.
  F10 a tests/ file that imports `forum.db` is selected by `select_tests`.
  F11 the real tree: every forum test that imports a source file directly is selected
      for it; the graph is not empty.
  F12 the real tree: the tests/ selection for a file outside the package is the same
      with the forum graph switched off.
"""

from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = REPO_ROOT / "src" / "engram" / "tools" / "run_touched_tests.py"

_spec = importlib.util.spec_from_file_location("run_touched_tests_5546", str(RUNNER_PATH))
_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runner)

FT = "src/forum/tests"


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def _repo(tmp_path: Path, files: dict[str, str]) -> str:
    base = {
        "pytest.ini": "[pytest]\n",
        "tests/__init__.py": "",
        "tests/test_zz_other.py": "z = 1\n",
        "src/forum/__init__.py": "",
        "src/forum/db.py": "D = 1\n",
        "src/forum/render.py": "R = 1\n",
        f"{FT}/test_zz_other.py": "z = 1\n",
    }
    base.update(files)
    _write(tmp_path, base)
    return str(tmp_path)


def _forum(changed, repo):
    return _runner.select_forum_tests(changed, repo)


def _select(changed, repo):
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        selected, _full, _reasons, _map = _runner.select_tests(changed, repo)
    return selected


# ---------------------------------------------------------------------------
# F1, F2 - the import forms
# ---------------------------------------------------------------------------

_FORMS = {
    "from_module": "from forum.db import f\n",
    "from_package_one_line": "from forum import db\n",
    "from_package_in_parentheses": "from forum import (\n    render,\n    db,\n)\n",
    "import_dotted": "import forum.db\n",
    "import_dotted_as": "import forum.db as d\n",
    "inside_a_function": "def go():\n    from forum import db\n    return db\n",
    "inside_a_function_dotted": "def go():\n    import forum.db\n",
}


@pytest.mark.parametrize("name", sorted(_FORMS))
def test_f1_f2_every_import_form_of_db_selects_the_test_for_db(tmp_path, name):
    repo = _repo(tmp_path, {
        f"{FT}/test_a.py": _FORMS[name],
    })
    got = _forum(["src/forum/db.py"], repo)
    assert f"{FT}/test_a.py" in got
    assert f"{FT}/test_zz_other.py" not in got


def test_f1_the_test_never_spells_the_file_name(tmp_path):
    # guard for the cell itself: layer 3 (name reference) must not be what selects it
    repo = _repo(tmp_path, {f"{FT}/test_a.py": "from forum.db import f\n"})
    assert "db.py" not in (Path(repo) / FT / "test_a.py").read_text()


# ---------------------------------------------------------------------------
# F3 - control, then the source file that imports db
# ---------------------------------------------------------------------------


def test_f3_control_render_only_importer_is_not_selected_for_db(tmp_path):
    repo = _repo(tmp_path, {f"{FT}/test_a.py": "from forum.render import R\n"})
    assert _forum(["src/forum/db.py"], repo) == []


@pytest.mark.parametrize("render_text", [
    "from forum.db import D\nR = 1\n",
    "from .db import D\nR = 1\n",
    "from . import db\nR = 1\n",
    "import forum.db\nR = 1\n",
    "def go():\n    from forum import db\n",
], ids=["absolute", "relative_dot_module", "relative_dot_import", "import_dotted", "in_function"])
def test_f3_it_is_selected_once_render_imports_db(tmp_path, render_text):
    repo = _repo(tmp_path, {
        "src/forum/render.py": render_text,
        f"{FT}/test_a.py": "from forum.render import R\n",
    })
    assert f"{FT}/test_a.py" in _forum(["src/forum/db.py"], repo)


def test_f3_transitive_through_two_source_files(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/render.py": "from .seed import S\n",
        "src/forum/seed.py": "from .db import D\nS = 1\n",
        f"{FT}/test_a.py": "from forum import render\n",
    })
    assert f"{FT}/test_a.py" in _forum(["src/forum/db.py"], repo)


# ---------------------------------------------------------------------------
# F4, F5, F6 - the sub-package
# ---------------------------------------------------------------------------


def _coord(extra: dict[str, str] | None = None) -> dict[str, str]:
    files = {
        "src/forum/coordination/__init__.py": "",
        "src/forum/coordination/store.py": "S = 1\n",
        f"{FT}/test_x.py": "from forum.coordination.store import S\n",
        f"{FT}/test_y.py": "from forum.coordination import store\n",
    }
    files.update(extra or {})
    return files


def test_f4_a_change_to_store_selects_both_forms(tmp_path):
    repo = _repo(tmp_path, _coord())
    got = _forum(["src/forum/coordination/store.py"], repo)
    assert f"{FT}/test_x.py" in got and f"{FT}/test_y.py" in got
    assert f"{FT}/test_zz_other.py" not in got


def test_f4_a_change_to_the_subpackage_init_selects_them_too(tmp_path):
    repo = _repo(tmp_path, _coord())
    got = _forum(["src/forum/coordination/__init__.py"], repo)
    assert f"{FT}/test_x.py" in got and f"{FT}/test_y.py" in got


def test_f4_a_change_to_the_package_init_selects_every_test_that_imports_the_package(tmp_path):
    repo = _repo(tmp_path, _coord())
    got = _forum(["src/forum/__init__.py"], repo)
    assert f"{FT}/test_x.py" in got and f"{FT}/test_y.py" in got
    assert f"{FT}/test_zz_other.py" not in got


def test_f5_a_name_re_exported_by_the_subpackage_init(tmp_path):
    repo = _repo(tmp_path, _coord({
        "src/forum/coordination/__init__.py": "from .store import S\n",
        f"{FT}/test_x.py": "from forum.coordination import S\n",
        f"{FT}/test_y.py": "y = 1\n",
    }))
    got = _forum(["src/forum/coordination/store.py"], repo)
    assert f"{FT}/test_x.py" in got
    assert f"{FT}/test_y.py" not in got


def test_f6_two_dots_leave_the_subpackage(tmp_path):
    repo = _repo(tmp_path, _coord({
        "src/forum/coordination/dm.py": "from ..db import D\n",
        f"{FT}/test_x.py": "from forum.coordination.dm import D\n",
        f"{FT}/test_y.py": "y = 1\n",
    }))
    got = _forum(["src/forum/db.py"], repo)
    assert f"{FT}/test_x.py" in got
    assert f"{FT}/test_y.py" not in got


def test_f6_two_dots_with_from_dots_import_a_module(tmp_path):
    repo = _repo(tmp_path, _coord({
        "src/forum/coordination/dm.py": "from .. import db\n",
        f"{FT}/test_x.py": "from forum.coordination import dm\n",
        f"{FT}/test_y.py": "y = 1\n",
    }))
    assert f"{FT}/test_x.py" in _forum(["src/forum/db.py"], repo)


def test_f6_a_subpackage_file_importing_a_sibling_by_relative_import(tmp_path):
    repo = _repo(tmp_path, _coord({
        "src/forum/coordination/dm.py": "from .store import S\n",
        f"{FT}/test_x.py": "from forum.coordination.dm import S\n",
        f"{FT}/test_y.py": "y = 1\n",
    }))
    got = _forum(["src/forum/coordination/store.py"], repo)
    assert f"{FT}/test_x.py" in got and f"{FT}/test_y.py" not in got


# ---------------------------------------------------------------------------
# F7 - the same stem in the package and in the sub-package
# ---------------------------------------------------------------------------


def test_f7_same_stem_each_change_selects_only_its_own_importers(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/store.py": "A = 1\n",
        "src/forum/coordination/__init__.py": "",
        "src/forum/coordination/store.py": "B = 1\n",
        f"{FT}/test_top.py": "from forum.store import A\n",
        f"{FT}/test_sub.py": "from forum.coordination.store import B\n",
    })
    top = _forum(["src/forum/store.py"], repo)
    sub = _forum(["src/forum/coordination/store.py"], repo)
    assert f"{FT}/test_top.py" in top and f"{FT}/test_sub.py" not in top
    assert f"{FT}/test_sub.py" in sub and f"{FT}/test_top.py" not in sub


# ---------------------------------------------------------------------------
# F8 - through a helper of src/forum/tests
# ---------------------------------------------------------------------------


def test_f8_through_a_helper_of_the_forum_tests(tmp_path):
    repo = _repo(tmp_path, {
        f"{FT}/_h.py": "from forum.db import D\n",
        f"{FT}/test_b.py": "from _h import D\n",
        f"{FT}/test_c.py": "from . import _h\n",
    })
    got = _forum(["src/forum/db.py"], repo)
    assert f"{FT}/test_b.py" in got and f"{FT}/test_c.py" in got
    assert f"{FT}/test_zz_other.py" not in got
    assert f"{FT}/_h.py" not in got


def test_f8_a_helper_imported_as_forum_tests_x_still_loads_the_package_init(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/__init__.py": "X = 1\n",
        f"{FT}/__init__.py": "",
        f"{FT}/_h.py": "H = 1\n",
        f"{FT}/test_b.py": "from forum.tests._h import H\n",
    })
    got = _forum(["src/forum/__init__.py"], repo)
    assert f"{FT}/test_b.py" in got
    assert f"{FT}/test_zz_other.py" not in got


def test_f8_through_two_helpers_and_a_source_file(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/render.py": "from .db import D\n",
        f"{FT}/_h1.py": "import _h2\n",
        f"{FT}/_h2.py": "def f():\n    import forum.render\n",
        f"{FT}/test_b.py": "import _h1\n",
    })
    assert f"{FT}/test_b.py" in _forum(["src/forum/db.py"], repo)


# ---------------------------------------------------------------------------
# F9 - a cycle ends; a syntax error does not crash
# ---------------------------------------------------------------------------


def test_f9_a_cycle_between_source_files_ends(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/db.py": "from forum.render import R\n",
        "src/forum/render.py": "from forum.db import D\n",
        f"{FT}/test_a.py": "from forum import render\n",
    })
    assert f"{FT}/test_a.py" in _forum(["src/forum/db.py"], repo)
    assert f"{FT}/test_a.py" in _forum(["src/forum/render.py"], repo)


def test_f9_a_source_file_with_a_syntax_error_has_no_imports(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/bad.py": "def (:\n    from forum.db import D\n",
        f"{FT}/test_a.py": "from forum import bad\n",
        f"{FT}/test_b.py": "from forum.render import R\n",
    })
    # no crash; the broken file is still reachable as a node, but it reaches nothing
    assert f"{FT}/test_a.py" in _forum(["src/forum/bad.py"], repo)
    assert f"{FT}/test_a.py" not in _forum(["src/forum/db.py"], repo)


def test_f9_a_test_file_with_a_syntax_error_does_not_crash(tmp_path):
    repo = _repo(tmp_path, {
        f"{FT}/test_a.py": "from forum.db import (\n",
        f"{FT}/test_b.py": "from forum.db import D\n",
    })
    got = _forum(["src/forum/db.py"], repo)
    assert f"{FT}/test_b.py" in got and f"{FT}/test_a.py" not in got


# ---------------------------------------------------------------------------
# F10 - the tests/ universe
# ---------------------------------------------------------------------------


def test_f10_a_tests_file_that_imports_forum_db_is_selected_by_select_tests(tmp_path):
    repo = _repo(tmp_path, {
        "tests/test_a.py": "from forum.db import D\n",
        "tests/test_b.py": "from forum import render\n",
    })
    selected = _select(["src/forum/db.py"], repo)
    assert "tests/test_a.py" in selected
    assert "tests/test_b.py" not in selected
    assert "tests/test_zz_other.py" not in selected


def test_f10_through_a_source_file_and_a_tests_helper(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/render.py": "from .db import D\n",
        "tests/_h.py": "import forum.render\n",
        "tests/test_a.py": "import _h\n",
    })
    assert "tests/test_a.py" in _select(["src/forum/db.py"], repo)


def test_f10_forum_tests_never_enter_the_tests_selection(tmp_path):
    repo = _repo(tmp_path, {
        "tests/test_a.py": "from forum.db import D\n",
        f"{FT}/test_f.py": "from forum.db import D\n",
    })
    selected = _select(["src/forum/db.py"], repo)
    assert not any(s.startswith("src/forum") for s in selected)


def test_f10_a_file_reached_only_through_the_graph_is_counted_and_not_unreferenced(tmp_path):
    repo = _repo(tmp_path, {"tests/test_a.py": "from forum.db import D\n"})
    detail: dict = {}
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        _runner.select_tests(["src/forum/db.py"], repo, detail=detail)
    assert detail["unreferenced"] == []
    assert detail["layers"]["l1_import_graph"] == 1


def test_f10_a_test_the_graph_reaches_is_not_called_map_only(tmp_path):
    repo = _repo(tmp_path, {
        "tests/test_a.py": "from forum.db import D\n",
        "tests/test_b.py": "x = 1\n",
    })
    by_map = ({"tests/test_a.py", "tests/test_b.py"}, False)
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
            mock.patch.object(_runner, "_resolve_convention_map", return_value=by_map):
        _sel, _full, _reasons, map_only = _runner.select_tests(["src/forum/db.py"], repo)
    assert map_only == {"tests/test_b.py"}


def test_f10_the_forum_tests_are_not_source_nodes(tmp_path):
    repo = _repo(tmp_path, {f"{FT}/_h.py": "x = 1\n", f"{FT}/test_f.py": "import _h\n"})
    nodes = _runner._forum_source_nodes(repo)
    assert "src/forum/db.py" in nodes.values()
    assert not [p for p in nodes.values() if p.startswith(FT + "/")]


def test_f10_one_memo_scope_keeps_two_checkouts_apart(tmp_path):
    a = _repo(tmp_path / "a", {f"{FT}/test_f.py": "from forum.db import D\n"})
    b = _repo(tmp_path / "b", {f"{FT}/test_f.py": "from forum.extra import E\n",
                               "src/forum/extra.py": "E = 1\n"})
    with _runner._scan_memo():
        assert _forum(["src/forum/db.py"], a) == [f"{FT}/test_f.py"]
        assert _forum(["src/forum/extra.py"], b) == [f"{FT}/test_f.py"]


def test_f10_a_later_selection_sees_a_file_that_changed_after_the_first(tmp_path):
    # The kept graph ends with its scope, also when the scope ends in an error.  Every selection opens a
    # scope of its own, so the last line calls the graph directly: only that can read a graph left behind.
    repo = _repo(tmp_path, {f"{FT}/test_f.py": "from forum.extra import E\n",
                            "src/forum/extra.py": "E = 1\n"})
    with pytest.raises(RuntimeError):
        with _runner._scan_memo():
            assert _forum(["src/forum/db.py"], repo) == []
            raise RuntimeError
    assert _runner._FORUM_MEMO is None and _runner._SCAN_MEMO is None
    (Path(repo) / "src/forum/extra.py").write_text("from forum.db import D\n", encoding="utf-8")
    assert _forum(["src/forum/db.py"], repo) == [f"{FT}/test_f.py"]
    assert _runner._forum_graph_hits(repo, FT)["src/forum/db.py"] == {f"{FT}/test_f.py"}


# ---------------------------------------------------------------------------
# F11, F12 - the real tree
# ---------------------------------------------------------------------------


def _dotted_of(path: str) -> str:
    parts = path[len("src/"):-len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _real_source_files() -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT / "src" / "forum"):
        dirnames[:] = [d for d in dirnames if d not in ("tests", "__pycache__")]
        for fn in filenames:
            if fn.endswith(".py"):
                out.append(os.path.relpath(os.path.join(dirpath, fn), REPO_ROOT).replace(os.sep, "/"))
    return sorted(out)


def _direct_loads(test_path: Path, dotted_to_path: dict[str, str]) -> set[str]:
    """Source files a test loads by its own import lines, by a small separate ast check.

    `import a.b.c` / `from a.b import c` load every prefix that is a file of the
    package, and `c` too when `a.b.c` is a file.  Absolute imports only.
    """
    tree = ast.parse(test_path.read_text(encoding="utf-8"))
    dotted: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            dotted += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            dotted.append(node.module)
            dotted += [f"{node.module}.{a.name}" for a in node.names]
    loaded: set[str] = set()
    for d in dotted:
        parts = d.split(".")
        for i in range(1, len(parts) + 1):
            hit = dotted_to_path.get(".".join(parts[:i]))
            if hit:
                loaded.add(hit)
    return loaded


def test_f11_real_tree_every_direct_importer_is_selected_and_the_graph_is_not_empty():
    sources = _real_source_files()
    assert len(sources) >= 20, sources
    dotted_to_path = {_dotted_of(p): p for p in sources}
    forum_tests = sorted((REPO_ROOT / FT).glob("test_*.py"))
    assert len(forum_tests) > 50
    direct = {p: set() for p in sources}
    for t in forum_tests:
        for p in _direct_loads(t, dotted_to_path):
            direct[p].add(str(t.relative_to(REPO_ROOT)))
    assert sum(len(v) for v in direct.values()) > 100  # the check itself finds importers
    missed = {}
    with _runner._scan_memo():  # one read of the tree for all sources
        for p in sources:
            got = set(_forum([p], str(REPO_ROOT)))
            lost = direct[p] - got
            if lost:
                missed[p] = sorted(lost)
    assert missed == {}


def test_f11_real_tree_the_graph_is_not_empty():
    hits = _runner._forum_graph_hits(str(REPO_ROOT), FT)
    assert "src/forum/db.py" in hits and len(hits["src/forum/db.py"]) > 20
    assert "src/forum/coordination/store.py" in hits


def test_f12_real_tree_a_file_outside_the_package_selects_the_same_with_the_graph_off():
    repo = str(REPO_ROOT)
    changed = ["src/engram/engramd_owner.py"]
    on = _select(changed, repo)
    assert hasattr(_runner, "_forum_graph_hits")
    with mock.patch.object(_runner, "_forum_graph_hits", return_value={}):
        off = _select(changed, repo)
    assert on == off
    assert on  # the selection is not empty, so the comparison says something


def test_f12_real_tree_forum_graph_off_selects_no_more_than_on_for_a_forum_file():
    repo = str(REPO_ROOT)
    changed = ["src/forum/server.py"]
    on = set(_select(changed, repo))
    with mock.patch.object(_runner, "_forum_graph_hits", return_value={}):
        off = set(_select(changed, repo))
    assert off <= on
