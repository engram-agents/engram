"""Contract cells: a module that a directory's own conftest.py imports is a full-suite trigger (part of #5543).

The fault: pytest loads a conftest by itself, so no test file names the link to a helper
that only the conftest imports.  A change to such a helper (`tests/_owner_store.py`) is a
change to every test of the directory, and the selector did not say so.

The contract, by cell group:

  K1  the real tree: `_hook_load_window.py`, `_owner_store.py`, and the two release
      helpers that tests/conftest.py loads by file name, are full-suite triggers, with the exact reason; `auth_plumbing.py` (the forum directory) is not:
      it selects every forum test and names the reason (amendment 1); `engram_core.py`,
      `forum/server.py` and `tools/forum.py`, which the conftests or their helpers
      import, are not; a helper that only tests import is not.
  K2  through the command line: tests/ helper: exit 7 and the JSON `full_reasons`;
      forum helper: exit 0, every forum test, `forum_full_reasons`, a banner line,
      not "unreferenced", the tests/ list as before; both together: exit 7 and both
      reasons in their keys; `forum_full_reasons` is [] for an ordinary change.
  K3  a planted chain conftest -> _a -> _b: both are triggers, the reason names the
      conftest and not the path between; `_c`, which only a test imports, is not.
  K4  every import form, at top level and inside a function, in both directories.
  K5  a cycle ends.
  K6  a deleted helper that is still imported is a trigger; one nobody imports is not.
  K7  a test file imported by the conftest is a trigger.
  K8  no conftest: nothing; a conftest or helper that cannot be parsed or read: one
      stderr line naming it, the walk goes on.
  K9  names that only look alike, sub-directories: not triggers.
  K10 a mixed list keeps both kinds of reason, in the order of the changed files; the
      reasons of existing triggers are unchanged.
  K11 cost: only the conftest and what it reaches are read; no walk when nothing under
      the two directories changed.
"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = REPO_ROOT / "src" / "engram" / "tools" / "run_touched_tests.py"

_spec = importlib.util.spec_from_file_location("run_touched_tests_5543", str(RUNNER_PATH))
_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runner)

T = "tests"
F = "src/forum/tests"
DIRS = {T: "tests", F: "forum.tests"}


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
    }
    base.update(files)
    _write(tmp_path, base)
    return str(tmp_path)


def _sel(changed, repo):
    """(selected, is_full, reasons) of select_tests, the guard set mocked out."""
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        selected, is_full, reasons, _map = _runner.select_tests(changed, repo)
    return selected, is_full, reasons


def _trig(tests_dir, changed, repo):
    """``(is_trigger, reasons)`` for one directory under the amended contract: a tests/
    trigger stops the selection (full suite); a forum one never does, it is reported
    apart (`forum_full_reasons`) and selects every forum test."""
    selected, is_full, reasons = _sel(changed, repo)
    if tests_dir == T:
        return is_full, reasons
    assert not is_full, "a forum helper must not stop the tests/ selection"
    hits = _runner._conftest_triggers(changed, repo, (F,))
    return bool(hits), list(hits.values())


def _why(path: str, tests_dir: str = T) -> str:
    return f"{path} (imported by {tests_dir}/conftest.py)"


# ---------------------------------------------------------------------------
# K1 - the real tree
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("helper", [
    "_hook_load_window.py", "_owner_store.py",
    "_release_server_copies.py", "_release_instance_modules.py",  # loaded by file name
])
def test_k1_real_tests_helper_of_the_conftest_is_a_full_trigger(helper):
    rel = f"tests/{helper}"
    selected, is_full, reasons = _sel([rel], str(REPO_ROOT))
    assert is_full
    assert selected == []
    assert reasons == [_why(rel)]
    assert _runner._trigger_universe(reasons[0]) == "tests/"


def test_k1_real_forum_helper_of_the_conftest_selects_every_forum_test_not_the_suite():
    rel = "src/forum/tests/auth_plumbing.py"
    root = str(REPO_ROOT)
    selected, is_full, reasons = _sel([rel], root)
    assert not is_full and reasons == []
    hits = _runner._conftest_triggers([rel], root, (F,))
    assert hits == {rel: _why(rel, F)}
    every = sorted(str(p.relative_to(REPO_ROOT)) for p in (REPO_ROOT / F).glob("test_*.py"))
    assert len(every) == _runner._count_forum_test_files(root) and every
    assert _runner.select_forum_tests([rel], root) == every
    assert _runner.select_forum_tests([rel], root, hits) == every


@pytest.mark.parametrize(
    "path", ["src/engram/engram_core.py", "src/forum/server.py", "tools/forum.py"]
)
def test_k1_a_source_file_that_a_conftest_or_its_helper_imports_is_not_a_trigger(path):
    assert (REPO_ROOT / path).exists()
    _selected, is_full, reasons = _sel([path], str(REPO_ROOT))
    assert not is_full
    assert reasons == []


def test_k1_a_helper_that_only_tests_import_is_not_a_trigger():
    helper = "tests/_s43_harness.py"
    stem = "_s43_harness"
    assert (REPO_ROOT / helper).exists()
    # precondition: no conftest of the tree names it, and no helper it reaches does
    for conf in ("tests/conftest.py", "src/forum/tests/conftest.py"):
        assert stem not in (REPO_ROOT / conf).read_text(encoding="utf-8")
    for reached in ("tests/_hook_load_window.py", "tests/_owner_store.py",
                    "src/forum/tests/auth_plumbing.py"):
        assert stem not in (REPO_ROOT / reached).read_text(encoding="utf-8")
    selected, is_full, reasons = _sel([helper], str(REPO_ROOT))
    assert not is_full and reasons == []
    assert "tests/test_bootstrap_owner_lock_5473.py" in selected  # selected as before: its importers


# ---------------------------------------------------------------------------
# K2 - through the command line
# ---------------------------------------------------------------------------


def _json_main(repo, changed, capsys, extra=()):
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=changed):
        rc = _runner.main(["--json", "--base", "HEAD", "--repo-root", repo, *extra])
    return rc, json.loads(capsys.readouterr().out)


def _forum_repo(tmp_path):
    return _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "A = 1\n",
        "tests/test_t.py": "import _a\n",
        "src/forum/tests/__init__.py": "",
        "src/forum/tests/conftest.py": "from forum.tests.auth_plumbing import w\n",
        "src/forum/tests/auth_plumbing.py": "w = 1\n",
        "src/forum/tests/test_a.py": "x = 1\n",
        "src/forum/tests/test_b.py": "x = 1\n",
    })


FORUM_HELPER = "src/forum/tests/auth_plumbing.py"
ALL_FORUM = ["src/forum/tests/test_a.py", "src/forum/tests/test_b.py"]


def test_k2_json_tests_helper_exit_7_and_full_reasons(capsys):
    rel = "tests/_owner_store.py"
    rc, d = _json_main(str(REPO_ROOT), [rel], capsys)
    assert rc == 7
    assert d["full"] is True
    assert d["full_reasons"] == [_why(rel)]
    assert d["selected"] == []
    assert d["forum_full_reasons"] == []


def test_k2_json_forum_helper_exit_0_every_forum_test_and_the_reason(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    rc, d = _json_main(repo, [FORUM_HELPER], capsys)
    assert rc == 0
    assert d["full"] is False and d["full_reasons"] == []
    assert d["forum_selected"] == ALL_FORUM
    assert d["forum_selected"] == sorted(
        str(p.relative_to(tmp_path)) for p in (tmp_path / F).glob("test_*.py"))
    assert d["forum_full_reasons"] == [_why(FORUM_HELPER, F)]
    assert FORUM_HELPER not in d["unreferenced"]  # it is resolved


def test_k2_forum_helper_leaves_the_tests_list_as_it_was(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    (tmp_path / "tests/_c.py").write_text("C = 1\n")
    (tmp_path / "tests/test_u.py").write_text("import _c\n")
    _rc, alone = _json_main(repo, ["tests/_c.py"], capsys)
    rc, pair = _json_main(repo, ["tests/_c.py", FORUM_HELPER], capsys)
    assert rc == 0
    assert "tests/test_u.py" in alone["selected"]
    assert pair["selected"] == alone["selected"]
    assert pair["layers"] == alone["layers"]
    assert pair["forum_selected"] == ALL_FORUM and alone["forum_selected"] == []


def test_k2_forum_helper_with_a_tests_trigger_exit_7_and_both_reasons(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    rc, d = _json_main(repo, [FORUM_HELPER, "tests/_a.py"], capsys)
    assert rc == 7
    assert d["full"] is True
    assert d["full_reasons"] == [_why("tests/_a.py")]
    assert d["forum_full_reasons"] == [_why(FORUM_HELPER, F)]
    assert d["forum_selected"] == []  # as today: the forum list stays empty on exit 7


@pytest.mark.parametrize("changed", [["tests/test_t.py"], ["pytest.ini"], ["docs/x.md"]])
def test_k2_forum_full_reasons_is_empty_for_an_ordinary_change(tmp_path, capsys, changed):
    repo = _forum_repo(tmp_path)
    _rc, d = _json_main(repo, changed, capsys)
    assert d["forum_full_reasons"] == []


def test_k2_forum_full_reasons_is_present_with_the_full_flag(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    with mock.patch.object(_runner, "guard_set", return_value=([], [])):
        rc = _runner.main(["--json", "--full", "--repo-root", repo])
    d = json.loads(capsys.readouterr().out)
    assert rc == 0 and d["forum_full_reasons"] == []


def test_k2_banner_tests_helper_names_the_reason_and_the_universe(capsys):
    rel = "tests/_owner_store.py"
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=[rel]):
        rc = _runner.main(["--dry-run", "--base", "HEAD", "--repo-root", str(REPO_ROOT)])
    assert rc == 7
    assert f"trigger: {_why(rel)}  [universe: tests/]" in capsys.readouterr().out


def test_k2_banner_forum_helper_has_a_line_with_the_reason(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=[FORUM_HELPER]):
        rc = _runner.main(["--dry-run", "--base", "HEAD", "--repo-root", repo])
    out = capsys.readouterr().out
    assert rc == 0
    line = f"[forum] every forum test is selected because of {_why(FORUM_HELPER, F)}"
    assert line in out.splitlines()
    assert "[forum] 2/2 forum test files selected:" in out


def test_k2_two_forum_helpers_name_both_reasons_in_json_and_in_text(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    second = "src/forum/tests/second_plumbing.py"
    (tmp_path / second).write_text("S = 1\n")
    (tmp_path / F / "conftest.py").write_text(
        "from forum.tests.auth_plumbing import w\nfrom forum.tests import second_plumbing\n")
    changed = [FORUM_HELPER, second]
    rc, d = _json_main(repo, changed, capsys)
    assert rc == 0
    assert d["forum_full_reasons"] == [_why(FORUM_HELPER, F), _why(second, F)]
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=changed):
        _runner.main(["--dry-run", "--base", "HEAD", "--repo-root", repo])
    lines = capsys.readouterr().out.splitlines()
    head = "[forum] every forum test is selected because of "
    assert [ln for ln in lines if ln.startswith(head)] == [
        head + _why(FORUM_HELPER, F), head + _why(second, F)]
    assert "[forum] 2/2 forum test files selected:" in lines


def test_k2_a_tests_helper_alone_selects_no_forum_test_when_asked_directly(tmp_path):
    # The command line stops at exit 7 before this shows, so the function is asked.
    repo = _forum_repo(tmp_path)
    assert _runner.select_forum_tests(["tests/_a.py"], repo) == []
    assert _runner.select_forum_tests([FORUM_HELPER], repo) == ALL_FORUM  # control


def test_k2_banner_without_a_forum_helper_has_no_such_line(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=["tests/test_t.py"]):
        _runner.main(["--dry-run", "--base", "HEAD", "--repo-root", repo])
    assert "every forum test is selected" not in capsys.readouterr().out


def test_k2_a_broken_forum_conftest_is_named_once_in_a_whole_run(tmp_path, capsys):
    repo = _forum_repo(tmp_path)
    (tmp_path / F / "conftest.py").write_text("def (:\n")
    with mock.patch.object(_runner, "guard_set", return_value=([], [])), \
         mock.patch.object(_runner, "_changed_files", return_value=[FORUM_HELPER]):
        _runner.main(["--json", "--base", "HEAD", "--repo-root", repo])
    err = capsys.readouterr().err
    assert len([ln for ln in err.splitlines() if "src/forum/tests/conftest.py" in ln]) == 1


# ---------------------------------------------------------------------------
# K3 - planted chain
# ---------------------------------------------------------------------------


def test_k3_chain_conftest_a_b_both_are_triggers_c_is_not(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "def fx():\n    import _a\n",
        "tests/_a.py": "def f():\n    import _b\n",
        "tests/_b.py": "B = 1\n",
        "tests/_c.py": "C = 1\n",
        "tests/test_t.py": "import _c\n",
    })
    for helper in ("_a", "_b"):
        _s, is_full, reasons = _sel([f"tests/{helper}.py"], repo)
        assert is_full
        # the reason names the conftest, not the path between
        assert reasons == [_why(f"tests/{helper}.py")]
    selected, is_full, reasons = _sel(["tests/_c.py"], repo)
    assert not is_full and reasons == []
    assert "tests/test_t.py" in selected  # selected as before: its importer
    assert "tests/test_zz_other.py" not in selected


def test_k3_chain_in_the_forum_directory(tmp_path):
    repo = _repo(tmp_path, {
        "src/forum/tests/__init__.py": "",
        "src/forum/tests/conftest.py": "from forum.tests._a import x\n",
        "src/forum/tests/_a.py": "from . import _b\n",
        "src/forum/tests/_b.py": "B = 1\n",
        "src/forum/tests/_c.py": "C = 1\n",
        "src/forum/tests/test_t.py": "from forum.tests import _c\n",
    })
    for helper in ("_a", "_b"):
        rel = f"src/forum/tests/{helper}.py"
        hit, reasons = _trig(F, [rel], repo)
        assert hit and reasons == [_why(rel, F)]
        assert _runner._trigger_universe(reasons[0]) == "src/forum/tests/"
    hit, reasons = _trig(F, ["src/forum/tests/_c.py"], repo)
    assert not hit and reasons == []


# ---------------------------------------------------------------------------
# K4 - every import form, in both directories, at top level and inside a function
# ---------------------------------------------------------------------------

FORMS = [
    "import _a",
    "from _a import x",
    "from {pkg}._a import x",
    "from {pkg} import _a",
    "from ._a import x",
    "from . import _a",
]


@pytest.mark.parametrize("inside_function", [False, True], ids=["top", "function"])
@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("tests_dir", [T, F])
def test_k4_import_forms(tmp_path, tests_dir, form, inside_function):
    line = form.format(pkg=DIRS[tests_dir])
    src = f"def fx():\n    {line}\n" if inside_function else f"{line}\n"
    repo = _repo(tmp_path, {
        f"{tests_dir}/__init__.py": "",
        f"{tests_dir}/conftest.py": src,
        f"{tests_dir}/_a.py": "x = 1\n",
    })
    rel = f"{tests_dir}/_a.py"
    is_full, reasons = _trig(tests_dir, [rel], repo)
    assert is_full, line
    assert reasons == [_why(rel, tests_dir)]


# A helper loaded by its file name (`spec_from_file_location`) has no import statement.
FILE_FORMS = [
    'P = Path(__file__).with_name("_a.py")',
    'P = Path(__file__).parent / "_a.py"',
    'P = os.path.dirname(__file__) + "/_a.py"',
    'P = ROOT / "{dir}/_a.py"',
]


@pytest.mark.parametrize("inside_function", [False, True], ids=["top", "function"])
@pytest.mark.parametrize("form", FILE_FORMS)
@pytest.mark.parametrize("tests_dir", [T, F])
def test_k4_helper_loaded_by_its_file_name(tmp_path, tests_dir, form, inside_function):
    line = form.format(dir=tests_dir)
    repo = _repo(tmp_path, {
        f"{tests_dir}/conftest.py": f"def fx():\n    {line}\n" if inside_function else f"{line}\n",
        f"{tests_dir}/_a.py": 'Q = "_b.py"\n',  # a second hop, also by name
        f"{tests_dir}/_b.py": "x = 1\n",
    })
    for rel in (f"{tests_dir}/_a.py", f"{tests_dir}/_b.py"):
        is_full, reasons = _trig(tests_dir, [rel], repo)
        assert is_full, (line, rel)
        assert reasons == [_why(rel, tests_dir)]


# Names with digits are common in tests/; `testlib` begins like a test file but is a helper.
@pytest.mark.parametrize("name", ["_a6_isolated", "_s41", "testlib", "Helper_2"])
def test_k4_every_kind_of_module_name_counts_as_a_file_name(tmp_path, name):
    repo = _repo(tmp_path, {
        "tests/conftest.py": f'P = Path(__file__).with_name("{name}.py")\n',
        f"tests/{name}.py": "x = 1\n",
    })
    assert _sel([f"tests/{name}.py"], repo)[1:] == (True, [_why(f"tests/{name}.py")])


def test_k4_one_line_that_imports_one_helper_and_names_another(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": 'import _a; P = "_b.py"\n',
        "tests/_a.py": "",
        "tests/_b.py": "",
    })
    assert _sel(["tests/_a.py", "tests/_b.py"], repo)[2] == [_why("tests/_a.py"), _why("tests/_b.py")]


def test_k6_deleted_helper_that_the_conftest_names_as_a_file_is_a_trigger(tmp_path):
    repo = _repo(tmp_path, {"tests/conftest.py": 'P = "_gone.py"\n'})
    assert _sel(["tests/_gone.py"], repo)[1:] == (True, [_why("tests/_gone.py")])


@pytest.mark.parametrize("line", [
    '"""Copies _a.py into the tree."""',   # prose, not a name
    'P = "sub/_a.py"',
    'P = "src/forum/tests/_a.py"',        # the other directory's helper
    'P = "x_a.py"',
    'P = "_a.pyc"',
    'P = "_a"',
    'P = b"_a.py"',
    '# "_a.py"',
])
def test_k9_text_that_is_not_the_file_name_is_not_a_trigger(tmp_path, line):
    repo = _repo(tmp_path, {"tests/conftest.py": f"{line}\n", "tests/_a.py": "x = 1\n"})
    assert _sel(["tests/_a.py"], repo)[1:] == (False, [])


def test_k9_a_test_file_that_the_conftest_only_lists_is_not_a_trigger(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": 'SLOW = {"test_a.py"}\n',
        "tests/test_a.py": "x = 1\n",
    })
    assert _sel(["tests/test_a.py"], repo)[1:] == (False, [])


# `types` is a module of the standard library; a helper of that name is still a helper.
def test_k9_helper_named_like_a_standard_module_is_a_trigger(tmp_path):
    repo = _repo(tmp_path, {"tests/conftest.py": "import types\n", "tests/types.py": "x = 1\n"})
    assert _sel(["tests/types.py"], repo)[1:] == (True, [_why("tests/types.py")])


@pytest.mark.parametrize("tests_dir", [T, F])
def test_k4_two_hops_with_a_different_form_per_hop(tmp_path, tests_dir):
    pkg = DIRS[tests_dir]
    repo = _repo(tmp_path, {
        f"{tests_dir}/__init__.py": "",
        f"{tests_dir}/conftest.py": f"from {pkg} import _a\n",
        f"{tests_dir}/_a.py": "def f():\n    from ._b import y\n",
        f"{tests_dir}/_b.py": "y = 1\n",
    })
    rel = f"{tests_dir}/_b.py"
    is_full, reasons = _trig(tests_dir, [rel], repo)
    assert is_full and reasons == [_why(rel, tests_dir)]


# ---------------------------------------------------------------------------
# K5 - a cycle ends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tests_dir", [T, F])
def test_k5_cycle_between_two_helpers_ends(tmp_path, tests_dir):
    repo = _repo(tmp_path, {
        f"{tests_dir}/__init__.py": "",
        f"{tests_dir}/conftest.py": "import _a\n",
        f"{tests_dir}/_a.py": "import _b\n",
        f"{tests_dir}/_b.py": "import _a\n",
        f"{tests_dir}/_free.py": "x = 1\n",
    })
    for helper in ("_a", "_b"):
        rel = f"{tests_dir}/{helper}.py"
        is_full, reasons = _trig(tests_dir, [rel], repo)
        assert is_full and reasons == [_why(rel, tests_dir)]
    is_full, _r = _trig(tests_dir, [f"{tests_dir}/_free.py"], repo)
    assert not is_full


def test_k5_a_helper_that_imports_the_conftest_itself_ends(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "import conftest\n",
    })
    _s, is_full, reasons = _sel(["tests/_a.py"], repo)
    assert is_full and reasons == [_why("tests/_a.py")]


# ---------------------------------------------------------------------------
# K6 - a deleted helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tests_dir", [T, F])
def test_k6_deleted_helper_that_the_conftest_still_imports_is_a_trigger(tmp_path, tests_dir):
    repo = _repo(tmp_path, {
        f"{tests_dir}/__init__.py": "",
        f"{tests_dir}/conftest.py": "def fx():\n    from _gone import g\n",
    })
    rel = f"{tests_dir}/_gone.py"
    assert not (tmp_path / rel).exists()
    is_full, reasons = _trig(tests_dir, [rel], repo)
    assert is_full and reasons == [_why(rel, tests_dir)]


def test_k6_deleted_helper_that_another_helper_still_imports_is_a_trigger(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "import _gone\n",
    })
    _s, is_full, reasons = _sel(["tests/_gone.py"], repo)
    assert is_full and reasons == [_why("tests/_gone.py")]


def test_k6_deleted_file_that_nothing_imports_is_not_a_trigger(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "A = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/_gone.py"], repo)
    assert not is_full and reasons == []


# ---------------------------------------------------------------------------
# K7 - a test file that the conftest imports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tests_dir", [T, F])
def test_k7_test_file_imported_by_the_conftest_is_a_trigger(tmp_path, tests_dir):
    repo = _repo(tmp_path, {
        f"{tests_dir}/__init__.py": "",
        f"{tests_dir}/conftest.py": "import test_shared\n",
        f"{tests_dir}/test_shared.py": "S = 1\n",
        f"{tests_dir}/test_other.py": "O = 1\n",
    })
    rel = f"{tests_dir}/test_shared.py"
    is_full, reasons = _trig(tests_dir, [rel], repo)
    assert is_full and reasons == [_why(rel, tests_dir)]
    is_full, _r = _trig(tests_dir, [f"{tests_dir}/test_other.py"], repo)
    assert not is_full


# ---------------------------------------------------------------------------
# K8 - no conftest; a conftest or helper that cannot be read or parsed
# ---------------------------------------------------------------------------


def test_k8_no_conftest_no_trigger_no_output(tmp_path, capsys):
    repo = _repo(tmp_path, {"tests/_a.py": "A = 1\n"})
    assert not (tmp_path / "tests/conftest.py").exists()
    _s, is_full, reasons = _sel(["tests/_a.py"], repo)
    assert not is_full and reasons == []
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""


def test_k8_broken_conftest_one_stderr_line_names_it_no_traceback(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "def (:\n",
        "tests/_a.py": "A = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/_a.py"], repo)
    assert not is_full and reasons == []
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "tests/conftest.py" in lines[0]
    assert "Traceback" not in err


def test_k8_the_changed_broken_conftest_is_still_a_trigger(tmp_path):
    repo = _repo(tmp_path, {"tests/conftest.py": "def (:\n"})
    _s, is_full, reasons = _sel(["tests/conftest.py"], repo)
    assert is_full and reasons == ["tests/conftest.py"]


# Both orders: the walk reads one helper before the other, and a walk that stops at
# the bad one loses nothing when the bad one comes last.
@pytest.mark.parametrize("first, second", [("_bad", "_good"), ("_good", "_bad")])
def test_k8_broken_helper_beside_a_good_one_walk_goes_on(tmp_path, capsys, first, second):
    repo = _repo(tmp_path, {
        "tests/conftest.py": f"import {first}\nimport {second}\n",
        "tests/_bad.py": "def (:\n",
        "tests/_good.py": "import _deep\n",
        "tests/_deep.py": "D = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/_deep.py"], repo)
    assert is_full and reasons == [_why("tests/_deep.py")]
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "tests/_bad.py" in lines[0]
    assert "Traceback" not in err


def test_k8_helper_with_a_byte_that_is_not_utf8_is_still_followed(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _latin\n",
        "tests/_behind.py": "B = 1\n",
    })
    # A Latin-1 byte in a comment.  The other readers of this tool read such a
    # file too, so its import must not drop out of the walk.
    (tmp_path / "tests/_latin.py").write_bytes(b"# caf\xe9\nimport _behind\n")
    _s, is_full, reasons = _sel(["tests/_behind.py"], repo)
    assert is_full and reasons == [_why("tests/_behind.py")]
    assert capsys.readouterr().err == ""


def test_k8_the_broken_helper_itself_is_still_a_trigger(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _bad\n",
        "tests/_bad.py": "def (:\n",
    })
    _s, is_full, reasons = _sel(["tests/_bad.py"], repo)
    assert is_full and reasons == [_why("tests/_bad.py")]
    capsys.readouterr()


@pytest.mark.parametrize("first, second", [("_unreadable", "_good"), ("_good", "_unreadable")])
def test_k8_helper_that_cannot_be_read_one_stderr_line_walk_goes_on(
    tmp_path, capsys, first, second,
):
    repo = _repo(tmp_path, {
        "tests/conftest.py": f"import {first}\nimport {second}\n",
        "tests/_good.py": "import _deep\n",
        "tests/_deep.py": "D = 1\n",
    })
    (tmp_path / "tests" / "_unreadable.py").mkdir()  # exists, but open() fails
    _s, is_full, reasons = _sel(["tests/_deep.py"], repo)
    assert is_full and reasons == [_why("tests/_deep.py")]
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "tests/_unreadable.py" in lines[0]
    assert "Traceback" not in err


# ---------------------------------------------------------------------------
# K9 - names that only look alike; sub-directories; the walk never leaves the directory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "from other._a import x",
        "from .._a import x",
        "from .. import _a",
        "import other._a",
        "from other import _a",
    ],
)
def test_k9_look_alike_import_is_not_a_trigger(tmp_path, line):
    repo = _repo(tmp_path, {
        "tests/conftest.py": f"{line}\n",
        "tests/_a.py": "x = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/_a.py"], repo)
    assert not is_full and reasons == []


# Names that begin like the package (``tests``) or like the conftest are ordinary helpers.
@pytest.mark.parametrize("stem", ["tests_common", "conftest_helpers"])
def test_k9_helper_named_like_the_package_or_the_conftest_is_a_trigger(tmp_path, stem):
    repo = _repo(tmp_path, {
        "tests/conftest.py": f"import {stem}\n",
        f"tests/{stem}.py": "import _deep\n",
        "tests/_deep.py": "D = 1\n",
    })
    for rel in (f"tests/{stem}.py", "tests/_deep.py"):
        _s, is_full, reasons = _sel([rel], repo)
        assert is_full and reasons == [_why(rel)]


def test_k9_a_file_in_a_sub_directory_is_not_a_trigger(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "from sub import _a\nimport sub._a\n",
        "tests/sub/__init__.py": "",
        "tests/sub/_a.py": "x = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/sub/_a.py"], repo)
    assert not is_full and reasons == []


def test_k9_the_walk_does_not_leave_the_directory(tmp_path):
    # the helper imports a module of the other directory and a source module; neither
    # becomes a trigger, though the stem `_f` also exists in the other directory
    repo = _repo(tmp_path, {
        "src/forum/tests/__init__.py": "",
        "src/forum/tests/conftest.py": "A = 1\n",
        "src/forum/tests/_f.py": "F = 1\n",
        "src/forum/server.py": "S = 1\n",
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "import _f\nfrom forum import server\nimport engram_core\n",
        "src/engram_core.py": "E = 1\n",
    })
    outside = ["src/forum/tests/_f.py", "src/forum/server.py", "src/engram_core.py"]
    for rel in outside:
        _s, is_full, reasons = _sel([rel], repo)
        assert not is_full and reasons == [], rel
    # the walk itself stays in the directory: only the helper of tests/ is reached
    reached = _runner._conftest_reached(repo, T, set(outside) | {"tests/_a.py"})
    assert reached == {"tests/_a.py"}


# ---------------------------------------------------------------------------
# K10 - mixed lists
# ---------------------------------------------------------------------------


def test_k10_mixed_list_keeps_both_reasons_in_the_order_of_the_changed_files(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "A = 1\n",
    })
    _s, is_full, reasons = _sel(["pytest.ini", "tests/_a.py"], repo)
    assert is_full
    assert reasons == ["pytest.ini", _why("tests/_a.py")]
    _s, is_full, reasons = _sel(["tests/_a.py", "pytest.ini"], repo)
    assert reasons == [_why("tests/_a.py"), "pytest.ini"]


def test_k10_both_universes_in_one_list_each_reason_in_its_own_key(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "A = 1\n",
        "src/forum/tests/__init__.py": "",
        "src/forum/tests/conftest.py": "import _b\n",
        "src/forum/tests/_b.py": "B = 1\n",
    })
    changed = ["src/forum/tests/_b.py", "tests/_a.py"]
    _s, is_full, reasons = _sel(changed, repo)
    assert is_full and reasons == [_why("tests/_a.py")]
    rc, d = _json_main(repo, changed, capsys)
    assert rc == 7
    assert d["full_reasons"] == [_why("tests/_a.py")]
    assert d["forum_full_reasons"] == [_why("src/forum/tests/_b.py", F)]


def test_k10_a_changed_conftest_keeps_its_plain_reason(tmp_path):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a\n",
        "tests/_a.py": "A = 1\n",
    })
    _s, is_full, reasons = _sel(["tests/conftest.py", "tests/_a.py"], repo)
    assert is_full
    assert reasons == ["tests/conftest.py", _why("tests/_a.py")]


# ---------------------------------------------------------------------------
# K11 - cost, and no walk without a changed file under the two directories
# ---------------------------------------------------------------------------


def test_k11_only_the_conftest_and_what_it_reaches_are_parsed(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "import _a  # MARK_CONFTEST\n",
        "tests/_a.py": "import _b  # MARK_A\n",
        "tests/_b.py": "B = 1  # MARK_B\n",
        "tests/_c.py": "C = 1  # MARK_C\n",
        "tests/test_t.py": "import _c  # MARK_T\n",
        "tests/test_broken.py": "def (:  # MARK_BROKEN\n",
    })
    real_parse = ast.parse
    parsed: list[str] = []

    def spy(source, *a, **k):
        if isinstance(source, str):
            parsed.append(source)
        return real_parse(source, *a, **k)

    with mock.patch.object(ast, "parse", spy):
        _s, is_full, reasons = _sel(["tests/_b.py"], repo)
    assert is_full and reasons == [_why("tests/_b.py")]
    marks = {m for m in ("CONFTEST", "A", "B", "C", "T", "BROKEN")
             if any(f"MARK_{m}\n" in s for s in parsed)}
    assert marks == {"CONFTEST", "A", "B"}
    assert capsys.readouterr().err == ""  # the unparseable test file was never looked at


def test_k11_no_changed_file_under_the_two_directories_no_walk(tmp_path, capsys):
    repo = _repo(tmp_path, {
        "tests/conftest.py": "def (:\n",  # would warn if walked
        "src/forum/tests/__init__.py": "",
        "src/forum/tests/conftest.py": "def (:\n",
        "m.py": "M = 1\n",
    })
    capsys.readouterr()
    _s, is_full, reasons = _sel(
        ["m.py", "docs/notes.md", "src/forum/db.py", "tests/data.json", f"{F}/data.json"], repo)
    assert not is_full and reasons == []
    assert capsys.readouterr().err == ""
