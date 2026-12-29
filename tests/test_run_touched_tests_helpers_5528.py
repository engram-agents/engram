"""Contract cells: the touched-test selection follows helpers inside a tests directory (part of #5528, #4891).

The fault: a test file that reaches changed code only through another module of its
own tests directory (a helper `_x.py`, or another test file) was not selected, and
nothing said so.

The contract, by cell group:

  H1  a helper imports module m inside a function, test_b imports only the helper:
      a change to m selects test_b (layer 1 through the helper).
  H2  the same through two helpers, and through a test file imported by another test.
  H3  control: a helper that does not reach m does not pull its tests in.
  H4  the real tree: a change to src/engram/engramd_owner.py selects
      tests/test_s43_ask_owner_5473.py.
  H5  layer 3 through a helper: a helper names `thing.sh`, the test does not, and a
      change to `thing.sh` selects the test.  Rules (a) and (b') are applied to each
      file's own text: the name in one file and the parent word in another does not
      meet (b').
  H6  a changed helper selects its importers, direct and through another helper; a
      test that does not import it stays out.
  H7  a cycle between two helpers ends and still selects.
  H8  every import form that counts, at top level or inside a function.
  H9  the forum pair of #4891 (test_a names the artifact, test_b imports the
      constant from test_a), with a control test that imports nothing.
  H10 a stem that is both a source module and a module of the tests directory: both
      changes select the importer; the two do not share a key.
  H11 a helper with a syntax error does not crash the selection.
  H12 conftest.py is not a node; nothing is kept between two selections; a changed
      helper counts its importers in layer 1, not as map residue.
  H13 a changed forum helper selects its importers; the text of a helper that does
      not parse still counts for layer 3; no helper is selected as a test.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = REPO_ROOT / "src" / "engram" / "tools" / "run_touched_tests.py"

_spec = importlib.util.spec_from_file_location("run_touched_tests_5528", str(RUNNER_PATH))
_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runner)


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def _repo(tmp_path: Path, files: dict[str, str]) -> str:
    base = {"pytest.ini": "[pytest]\n", "tests/__init__.py": "", "tests/test_zz_other.py": "z = 1\n"}
    base.update(files)
    _write(tmp_path, base)
    return str(tmp_path)


def _select(changed, repo):
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        selected, _full, _reasons, _map = _runner.select_tests(changed, repo)
    return selected


def _forum(changed, repo):
    return _runner.select_forum_tests(changed, repo)


# ---------------------------------------------------------------------------
# H1 - layer 1 through a helper
# ---------------------------------------------------------------------------


def test_h1_helper_imports_m_inside_a_function_test_imports_only_the_helper(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h.py": "def f():\n    import m\n    return m.M\n",
        "tests/test_b.py": "import _h\n",
    })
    selected = _select(["m.py"], repo)
    assert "tests/test_b.py" in selected
    assert "tests/test_zz_other.py" not in selected


# ---------------------------------------------------------------------------
# H2 - two helpers; a test file imported by another test
# ---------------------------------------------------------------------------


def test_h2_through_two_helpers(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h1.py": "import _h2\n",
        "tests/_h2.py": "def f():\n    import m\n",
        "tests/test_b.py": "import _h1\n",
    })
    assert "tests/test_b.py" in _select(["m.py"], repo)


def test_h2_through_a_test_file_imported_by_another_test(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/test_d.py": "import m\nX = 1\n",
        "tests/test_c.py": "from tests.test_d import X\n",
    })
    selected = _select(["m.py"], repo)
    assert "tests/test_d.py" in selected
    assert "tests/test_c.py" in selected


# ---------------------------------------------------------------------------
# H3 - control: a helper that does not reach m pulls nothing in
# ---------------------------------------------------------------------------


def test_h3_a_helper_that_does_not_reach_m_does_not_pull_its_tests_in(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "n.py": "N = 1\n",
        "tests/_h.py": "import m\n",
        "tests/_clean.py": "import n\nimport os\n",
        "tests/test_b.py": "import _h\n",
        "tests/test_c.py": "import _clean\n",
    })
    selected = _select(["m.py"], repo)
    assert "tests/test_b.py" in selected
    assert "tests/test_c.py" not in selected


# ---------------------------------------------------------------------------
# H4 - the real tree
# ---------------------------------------------------------------------------


def test_h4_real_tree_engramd_owner_selects_the_s43_end_to_end_test():
    selected, is_full, _reasons, _map = _runner.select_tests(
        ["src/engram/engramd_owner.py"], str(REPO_ROOT)
    )
    assert is_full is False
    assert "tests/test_s43_ask_owner_5473.py" in selected


# ---------------------------------------------------------------------------
# H5 - layer 3 through a helper; (a) and (b') per file, never on joined text
# ---------------------------------------------------------------------------


def test_h5_a_helper_names_the_file_the_test_does_not(tmp_path):
    repo = _repo(tmp_path, {
        "thing.sh": "#!/bin/sh\n",
        "tests/_h.py": 'ARTIFACT = "thing.sh"\n',
        "tests/test_b.py": "import _h\n",
    })
    selected = _select(["thing.sh"], repo)
    assert "tests/test_b.py" in selected
    assert "tests/test_zz_other.py" not in selected


def test_h5_the_helper_may_meet_rule_b_prime_with_its_own_text(tmp_path):
    repo = _repo(tmp_path, {
        "deploy/thing.sh": "#!/bin/sh\n",
        "other/thing.sh": "#!/bin/sh\n",
        "tests/_h.py": 'ARTIFACT = "deploy" + "/thing.sh"\n',
        "tests/test_b.py": "import _h\n",
    })
    assert "tests/test_b.py" in _select(["deploy/thing.sh"], repo)


def test_h5_control_name_in_one_file_and_parent_word_in_another_does_not_meet_rule_b_prime(tmp_path):
    repo = _repo(tmp_path, {
        "deploy/thing.sh": "#!/bin/sh\n",
        "other/thing.sh": "#!/bin/sh\n",
        # the helper names the file but not its parent word; the test names the
        # parent word but not the file.  Joined, the two would meet (b'); apart, never.
        "tests/_h.py": 'ARTIFACT = "thing.sh"\n',
        "tests/test_b.py": "import _h\nWHERE = 'deploy'\n",
    })
    assert "tests/test_b.py" not in _select(["deploy/thing.sh"], repo)


# ---------------------------------------------------------------------------
# H6 - a changed module of the tests directory selects every test whose closure holds it
# ---------------------------------------------------------------------------


def test_h6_a_changed_helper_selects_importers_direct_and_through_another_helper(tmp_path):
    repo = _repo(tmp_path, {
        "tests/_h.py": "H = 1\n",
        "tests/_h2.py": "import _h\n",
        "tests/test_direct.py": "import _h\n",
        "tests/test_via.py": "import _h2\n",
        "tests/test_out.py": "x = 1\n",
    })
    selected = _select(["tests/_h.py"], repo)
    assert "tests/test_direct.py" in selected
    assert "tests/test_via.py" in selected
    assert "tests/test_out.py" not in selected
    # a helper in between is not a test file: it never enters the pytest list
    assert "tests/_h2.py" not in selected
    assert "tests/test_zz_other.py" not in selected


# ---------------------------------------------------------------------------
# H7 - a cycle ends and still selects
# ---------------------------------------------------------------------------


def test_h7_a_cycle_between_two_helpers_ends_and_still_selects(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h1.py": "import _h2\n",
        "tests/_h2.py": "import _h1\nimport m\n",
        "tests/test_b.py": "import _h1\n",
    })
    assert "tests/test_b.py" in _select(["m.py"], repo)
    # the changed helper too: both members of the cycle select the importer
    assert "tests/test_b.py" in _select(["tests/_h2.py"], repo)
    assert "tests/test_b.py" in _select(["tests/_h1.py"], repo)


# ---------------------------------------------------------------------------
# H8 - each import form that counts
# ---------------------------------------------------------------------------

_TESTS_FORMS = [
    "import _h\n",
    "from _h import a\n",
    "from tests._h import a\n",
    "from tests import _h\n",
    "def f():\n    import _h\n",
    "def f():\n    from tests import _h\n",
    "from ._h import a\n",
    "from . import _h\n",
]

_FORUM_FORMS = [
    "import _h\n",
    "from _h import a\n",
    "from forum.tests._h import a\n",
    "from forum.tests import _h\n",
    "def f():\n    from forum.tests import _h\n",
    "from ._h import a\n",
    "from . import _h\n",
]


@pytest.mark.parametrize("form", _TESTS_FORMS)
def test_h8_import_forms_of_the_tests_universe(tmp_path, form):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h.py": "import m\na = 1\n",
        "tests/test_b.py": form,
    })
    assert "tests/test_b.py" in _select(["m.py"], repo)


@pytest.mark.parametrize("form", _FORUM_FORMS)
def test_h8_import_forms_of_the_forum_universe(tmp_path, form):
    repo = _repo(tmp_path, {
        "src/forum/fmod.py": "F = 1\n",
        "src/forum/tests/_h.py": "import fmod\na = 1\n",
        "src/forum/tests/test_b.py": form,
        "src/forum/tests/test_zz.py": "z = 1\n",
    })
    got = _forum(["src/forum/fmod.py"], repo)
    assert got == ["src/forum/tests/test_b.py"]


@pytest.mark.parametrize("form", ["from .._h import a\n", "from .. import _h\n", "import other._h\n", "from other import _h\n"])
def test_h8_control_a_module_of_another_package_with_the_same_stem(tmp_path, form):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h.py": "import m\na = 1\n",
        "tests/test_b.py": form,
    })
    assert "tests/test_b.py" not in _select(["m.py"], repo)
    assert "tests/test_b.py" not in _select(["tests/_h.py"], repo)


def test_h8_real_tree_a_forum_test_borrowed_by_a_relative_import():
    got = _forum(["src/forum/tests/test_forum_auth_1459.py"], str(REPO_ROOT))
    assert "src/forum/tests/test_startup_revocation_1459.py" in got


# ---------------------------------------------------------------------------
# H9 - the forum pair of #4891
# ---------------------------------------------------------------------------


def test_h9_forum_test_that_borrows_an_artifact_constant_is_selected(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/thing.sh": "#!/bin/sh\n",
        "src/forum/tests/test_a.py": 'ARTIFACT = ROOT / "thing.sh"\nX = 1\n',
        "src/forum/tests/test_b.py": "from forum.tests.test_a import X\n",
        "src/forum/tests/test_c.py": "c = 1\n",
    })
    got = _forum(["src/forum/thing.sh"], repo)
    assert "src/forum/tests/test_a.py" in got
    assert "src/forum/tests/test_b.py" in got
    assert "src/forum/tests/test_c.py" not in got


# ---------------------------------------------------------------------------
# H10 - a stem that is both a source module and a module of the tests directory
# ---------------------------------------------------------------------------


def _dup_repo(tmp_path: Path) -> str:
    return _repo(tmp_path, {
        "dup.py": "import n\n",
        "m.py": "M = 1\n",
        "n.py": "N = 1\n",
        "tests/dup.py": "import m\n",
        "tests/test_b.py": "import dup\n",
    })


def test_h10_a_change_to_the_source_module_selects_the_importer(tmp_path):
    assert "tests/test_b.py" in _select(["dup.py"], _dup_repo(tmp_path))


def test_h10_a_change_to_the_tests_directory_module_selects_the_importer(tmp_path):
    assert "tests/test_b.py" in _select(["tests/dup.py"], _dup_repo(tmp_path))


def test_h10_the_two_keep_their_own_imports(tmp_path):
    repo = _dup_repo(tmp_path)
    # n is reached through the source dup, m through the tests-directory dup
    assert "tests/test_b.py" in _select(["n.py"], repo)
    assert "tests/test_b.py" in _select(["m.py"], repo)


# ---------------------------------------------------------------------------
# H11 - a helper that does not parse
# ---------------------------------------------------------------------------


def test_h11_a_helper_with_a_syntax_error_does_not_crash_the_selection(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_bad.py": "def (:\n",
        "tests/test_b.py": "import _bad\n",
        "tests/test_c.py": "import m\n",
    })
    selected = _select(["m.py"], repo)
    assert "tests/test_c.py" in selected
    assert "tests/test_b.py" not in selected
    # the broken helper itself changed: its importer is still selected
    assert "tests/test_b.py" in _select(["tests/_bad.py"], repo)


# ---------------------------------------------------------------------------
# H12 - conftest.py is not a node; nothing is kept between two selections
# ---------------------------------------------------------------------------


def test_h12_a_test_that_imports_from_conftest_does_not_inherit_its_imports(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/conftest.py": "import m\nfix = 1\n",
        "tests/_h.py": "import m\n",
        "tests/test_b.py": "from conftest import fix\n",
        "tests/test_c.py": "import _h\n",
    })
    selected = _select(["m.py"], repo)
    assert "tests/test_c.py" in selected
    assert "tests/test_b.py" not in selected


def test_h12_a_second_selection_in_one_process_reads_the_tree_again(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "tests/_h.py": "import os\n",
        "tests/test_b.py": "import _h\n",
    })
    assert "tests/test_b.py" not in _select(["m.py"], repo)
    (tmp_path / "tests" / "_h.py").write_text("import m\n", encoding="utf-8")
    assert "tests/test_b.py" in _select(["m.py"], repo)


def test_h12_a_changed_helper_counts_its_importers_in_layer_1(tmp_path):
    repo = _repo(tmp_path, {
        "tests/_h.py": "H = 1\n",
        "tests/test_b.py": "import _h\n",
        "tests/test_c.py": "import _h\n",
    })
    detail: dict = {}
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        _runner.select_tests(["tests/_h.py"], repo, detail=detail)
    assert detail["layers"]["l1_import_graph"] == 2
    assert detail["unreferenced"] == []


# ---------------------------------------------------------------------------
# H13 - the changed-helper rule in the forum universe; the text of a file that
# does not parse still counts for layer 3
# ---------------------------------------------------------------------------


def test_h13_a_changed_forum_helper_selects_its_importers(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/tests/_h.py": "H = 1\n",
        "src/forum/tests/test_b.py": "from forum.tests._h import H\n",
        "src/forum/tests/test_c.py": "c = 1\n",
    })
    assert _forum(["src/forum/tests/_h.py"], repo) == ["src/forum/tests/test_b.py"]


def test_h13_a_helper_that_does_not_parse_still_names_a_file(tmp_path):
    repo = _repo(tmp_path, {
        "thing.sh": "#!/bin/sh\n",
        "tests/_bad.py": 'ARTIFACT = "thing.sh"\ndef (:\n',
        "tests/test_b.py": "import _bad\n",
    })
    assert "tests/test_b.py" in _select(["thing.sh"], repo)


def test_h13_a_helper_that_names_a_file_is_not_itself_selected(tmp_path):
    repo = _repo(tmp_path, {
        "m.py": "M = 1\n",
        "thing.sh": "#!/bin/sh\n",
        "tests/_h.py": 'import m\nARTIFACT = "thing.sh"\n',
        "tests/test_b.py": "import _h\n",
    })
    assert _select(["m.py", "thing.sh"], repo) == ["tests/test_b.py"]


def test_h12_a_test_reached_by_import_and_by_the_map_is_not_map_residue(tmp_path):
    repo = _repo(tmp_path, {
        "tests/_h.py": "H = 1\n",
        "tests/test_b.py": "import _h\n",
        "tests/test_c.py": "c = 1\n",
    })
    both = {"tests/test_b.py", "tests/test_c.py"}
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_resolve_convention_map", return_value=(both, False)):
        selected, _full, _reasons, map_selected = _runner.select_tests(["tests/_h.py"], repo)
    assert both <= set(selected)
    assert map_selected == {"tests/test_c.py"}
