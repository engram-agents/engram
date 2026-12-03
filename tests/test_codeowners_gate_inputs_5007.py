"""#5007 phase 2: the files a gate READS must be owned too, and the check must find a new one by itself.

#5000 (tools/codeowners_coverage.py) owns the files the workflows RUN. A gate also depends on files it does not run: a conftest, a
requirements list, a helper module its test imports, a baseline. Editing one of those can change a gate's result with no owner review. This
phase adds a declared map (GATE_INPUTS: path -> (class, reason)) and four drift rules that find an undeclared one, default-deny:

D1  test-run config: any conftest.py, pytest.ini, setup.cfg, tox.ini or pyproject.toml in the repo tree.
D2  dependency specs: a file named after `-r`, `--requirement` or `--requirement=` in a workflow `run:` block.
D3  code loaded by path: a `.py` literal in a NON-TEST domain script that makes a load-by-path call (spec_from_file_location, run_path,
    SourceFileLoader), unless the literal resolves to a file already in the #5000 domain. A test file that loads a helper by path is out of
    scope (D4 sees imports only; a Known limit).
D4  test helpers: a non-test module under tests/ or src/forum/tests/ that a DOMAIN test file imports, followed through helper imports.

These are the contract cells, written before the implementation (commit 1: the tool carries the empty constants and the empty report fields,
so every cell is red by assertion, never by ImportError).

G1  The real tree, with the real constants: the check exits 0, GATE_INPUTS is exactly the 14 paths listed below, each exists, D1 to D4 find
    nothing undeclared.
G2  A declared path that does not exist is reported stale and the check exits 1.
G3  A declared path no CODEOWNERS rule owns is reported with its suggested line and the check exits 1; owning it makes it green.
D1  A planted `sub/conftest.py` (and the four other names) is undeclared and red; declaring and owning it is green; a dot-directory is skipped.
D2  A planted `pip install -r requirements/new.txt` is undeclared and red, in the three spellings; declared is green.
D3  A planted non-test domain script that loads a sibling by path is red; an exemption makes it green; a stale exemption is red; the same
    literal in a script with no load call is green; the same load in a domain TEST file is green (pins the scope); a literal that resolves to a
    file already in the #5000 domain is green.
D4  Two-sided (the design owner asked for exactly this): a helper imported by a domain test file is red, a helper imported only by a test file
    no workflow runs stays green, and a helper imported by a helper is red too.
T1  The failure text says a declaration means every later change needs a code-owner approval, and points at issue #5007 for an exemption.

Synthetic repositories live under tmp_path (they have no git, so every rule walks the tree). An autouse fixture blanks the declared maps for
every cell, so a synthetic repo is not red because the REAL declarations read as stale in it; G1 puts the real ones back.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "codeowners_coverage.py"
OWNERS = "@owner-a @owner-b"


def _load():
    spec = importlib.util.spec_from_file_location("codeowners_coverage", TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # a dataclass in the module resolves its annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


cc = _load()
_REAL = {
    "GATE_INPUTS": dict(cc.GATE_INPUTS),
    "GATE_INPUT_EXEMPTIONS": dict(cc.GATE_INPUT_EXEMPTIONS),
    "DIRECTORY_INVOCATIONS": dict(cc.DIRECTORY_INVOCATIONS),
}

# The 14 files, as a literal: the design owner's list. Adding a 15th is a decision, so it is a test edit.
EXPECTED_GATE_INPUTS = {
    "src/build/engine/home_path_class.py": "loaded-by-path",
    "src/engram/tools/policy_guard_list.py": "loaded-by-path",
    "pytest.ini": "test-run-config",
    "conftest.py": "test-run-config",
    "tests/conftest.py": "test-run-config",
    "src/forum/tests/conftest.py": "test-run-config",
    ".coveragerc": "test-run-config",
    "requirements/requirements-dev.txt": "dependency-spec",
    "src/forum/requirements.txt": "dependency-spec",
    "src/forum/tests/auth_plumbing.py": "test-helper",
    "tests/_hook_load_window.py": "test-helper",
    "tests/_owner_store.py": "test-helper",
    "tests/cascade_playbox.py": "test-helper",
    "tests/data/truncating_writes_baseline_4380.txt": "baseline",
}


@pytest.fixture(autouse=True)
def _blank_declarations(monkeypatch):
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {})


# ---------------------------------------------------------------------------------------------------------------------------------------
# Synthetic repositories.
# ---------------------------------------------------------------------------------------------------------------------------------------
_RUN_PATH = re.compile(r"(?<![\w./$-])((?:tools|src|tests)/[\w./-]*\.py)\b")


def _workflow(*run_lines: str) -> str:
    body = "\n".join(f"          {ln}" for ln in run_lines)
    return "name: w\non: pull_request\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - name: s\n        run: |\n" + body + "\n"


def _repo(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    run_lines: tuple[str, ...] = ("python3 tools/gate.py",),
    codeowners_rules: tuple[str, ...] = ("/tools/", "/tests/", "/sub/", "/src/", "/requirements/"),
) -> Path:
    """A synthetic repository: one workflow with `run_lines`, CODEOWNERS owning `/.github/` and `codeowners_rules`, `files` written, and every
    .py the run lines name present (empty when `files` does not give it). The default has a trivial tools/gate.py, so no rule has a finding."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "w.yml").write_text(_workflow(*run_lines))
    (tmp_path / ".github" / "CODEOWNERS").write_text("".join(f"{r} {OWNERS}\n" for r in ("/.github/", *codeowners_rules)))
    for rel, text in (files or {}).items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    for ln in run_lines:
        for m in _RUN_PATH.finditer(ln):
            f = tmp_path / m.group(1)
            if not f.exists():
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("")
    return tmp_path


def _exit(root: Path) -> int:
    try:
        return cc.main(["--repo-root", str(root)])
    except SystemExit as e:
        return e.code


def _declare(monkeypatch, *paths: str, cls: str = "test-helper") -> None:
    monkeypatch.setattr(cc, "GATE_INPUTS", {p: (cls, "a reason") for p in paths})


def _undeclared(report, rule: str | None = None) -> dict[str, list[tuple[str, str]]]:
    if rule is None:
        return dict(report.undeclared_inputs)
    return {p: [x for x in places if x[0] == rule] for p, places in report.undeclared_inputs.items() if any(x[0] == rule for x in places)}


# ---------------------------------------------------------------------------------------------------------------------------------------
# G1: the real tree.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_g1_real_tree_declares_the_14_files_and_every_rule_is_quiet(monkeypatch, capsys):
    """G1. Mutation: a rule that over-reports on the real tree, a 15th declared path, a missing one, or a wrong class turns this red."""
    monkeypatch.setattr(cc, "GATE_INPUTS", dict(_REAL["GATE_INPUTS"]))
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", dict(_REAL["GATE_INPUT_EXEMPTIONS"]))
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", dict(_REAL["DIRECTORY_INVOCATIONS"]))
    assert set(cc.GATE_INPUTS) == set(EXPECTED_GATE_INPUTS), (
        f"GATE_INPUTS differs from the 14 declared files: extra {sorted(set(cc.GATE_INPUTS) - set(EXPECTED_GATE_INPUTS))}, "
        f"missing {sorted(set(EXPECTED_GATE_INPUTS) - set(cc.GATE_INPUTS))}"
    )
    for path, (cls, reason) in cc.GATE_INPUTS.items():
        assert cls == EXPECTED_GATE_INPUTS[path], f"{path}: class {cls!r}, expected {EXPECTED_GATE_INPUTS[path]!r}"
        assert reason.strip(), f"{path}: empty reason"
    for path in EXPECTED_GATE_INPUTS:
        assert (ROOT / path).is_file(), f"declared gate input {path} does not exist in this tree"
    report = cc.check(ROOT)
    for rule in ("D1", "D2", "D3", "D4"):
        assert not _undeclared(report, rule), f"{rule} found undeclared files on the real tree: {_undeclared(report, rule)}"
    assert not report.stale_inputs, report.stale_inputs
    assert not report.stale_input_exemptions, report.stale_input_exemptions
    assert set(cc.GATE_INPUT_EXEMPTIONS) == {
        ("src/engram/tools/scan-leaks.py", "test_release_cutover.py"),
        ("src/engram/tools/run_touched_tests.py", "__init__.py"),
    }
    assert not report.uncovered, report.uncovered
    assert _exit(ROOT) == 0, capsys.readouterr().out


def _real_constants(monkeypatch, exemptions=None):
    monkeypatch.setattr(cc, "GATE_INPUTS", dict(_REAL["GATE_INPUTS"]))
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", dict(_REAL["GATE_INPUT_EXEMPTIONS"] if exemptions is None else exemptions))
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", dict(_REAL["DIRECTORY_INVOCATIONS"]))


_REAL_EXEMPTIONS = {
    ("src/engram/tools/scan-leaks.py", "test_release_cutover.py"): "tests/test_release_cutover.py",
    ("src/engram/tools/run_touched_tests.py", "__init__.py"): "src/engram/tools/__init__.py",
}


def test_g1b_the_real_exemptions_are_exactly_these_and_each_one_is_live(monkeypatch):
    """G1b (the real-tree exemption pin; it keeps the #5000 file's blanking fixture from hiding a real-tree drift). The real
    GATE_INPUT_EXEMPTIONS equal exactly the expected entries, and each is live: removing one makes the real-tree check red with that entry's
    literal undeclared; an extra entry no script names is stale and red. Mutation: an exemption ignored, or a stale one not reported, turns
    this red."""
    _real_constants(monkeypatch)
    assert set(cc.GATE_INPUT_EXEMPTIONS) == set(_REAL_EXEMPTIONS), sorted(cc.GATE_INPUT_EXEMPTIONS)
    assert not cc.check(ROOT).undeclared_inputs
    for key, target in _REAL_EXEMPTIONS.items():
        _real_constants(monkeypatch, {k: v for k, v in _REAL["GATE_INPUT_EXEMPTIONS"].items() if k != key})
        found = cc.check(ROOT).undeclared_inputs
        assert list(found) == [target], f"removing {key} should leave only {target} undeclared, got {sorted(found)}"
        assert _exit(ROOT) == 1
    _real_constants(monkeypatch, {**_REAL["GATE_INPUT_EXEMPTIONS"], ("src/engram/tools/scan-leaks.py", "nope.py"): "extra"})
    assert cc.check(ROOT).stale_input_exemptions == [("src/engram/tools/scan-leaks.py", "nope.py")]
    assert _exit(ROOT) == 1


# ---------------------------------------------------------------------------------------------------------------------------------------
# G2, G3: the declared map itself.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_g2_a_stale_declared_path_is_reported_and_exits_1(tmp_path, monkeypatch):
    """G2. Mutation: a check that never looks whether a declared path exists turns this red."""
    root = _repo(tmp_path)
    assert _exit(root) == 0  # control: the synthetic repo is green with nothing declared
    _declare(monkeypatch, "tools/gone.txt", cls="baseline")
    report = cc.check(root)
    assert report.stale_inputs == ["tools/gone.txt"], report.stale_inputs
    assert _exit(root) == 1


def test_g3_a_declared_path_no_rule_owns_is_reported_with_its_line_and_exits_1(tmp_path, monkeypatch):
    """G3, two-sided. Mutation: a check that skips the ownership test for declared paths turns this red."""
    root = _repo(tmp_path, {"lonely/data.txt": "x\n"})
    _declare(monkeypatch, "lonely/data.txt", cls="baseline")
    report = cc.check(root)
    assert [(p, line) for p, _wf, _ln, line in report.uncovered] == [("lonely/data.txt", f"/lonely/data.txt {OWNERS}")], report.uncovered
    assert _exit(root) == 1
    owned = _repo(tmp_path / "owned", {"lonely/data.txt": "x\n"}, codeowners_rules=("/tools/", "/lonely/data.txt"))
    assert not cc.check(owned).uncovered
    assert _exit(owned) == 0


# ---------------------------------------------------------------------------------------------------------------------------------------
# D1: test-run config.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_d1_a_planted_conftest_is_undeclared_and_declaring_and_owning_it_is_green(tmp_path, monkeypatch):
    """D1, two-sided. Mutation: rule D1 switched off turns this red."""
    root = _repo(tmp_path, {"sub/conftest.py": "import pytest\n"})
    report = cc.check(root)
    assert list(_undeclared(report, "D1")) == ["sub/conftest.py"], report.undeclared_inputs
    assert _exit(root) == 1
    _declare(monkeypatch, "sub/conftest.py", cls="test-run-config")
    report = cc.check(root)
    assert not report.undeclared_inputs and not report.uncovered and not report.stale_inputs
    assert _exit(root) == 0
    # declared but not owned: still red, for the ownership reason (G3's path), not the drift reason
    unowned = _repo(tmp_path / "unowned", {"sub/conftest.py": ""}, codeowners_rules=("/tools/",))
    assert not cc.check(unowned).undeclared_inputs
    assert cc.check(unowned).uncovered and _exit(unowned) == 1


@pytest.mark.parametrize("name", ["conftest.py", "pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml"])
def test_d1_every_test_run_config_name_is_found_at_any_depth(tmp_path, name):
    """D1. Mutation: a name dropped from the rule's list turns that case red."""
    root = _repo(tmp_path, {f"a/b/{name}": "", f"{name}": ""})
    assert sorted(_undeclared(cc.check(root), "D1")) == sorted([name, f"a/b/{name}"])


def test_d1_skips_dot_directories(tmp_path):
    """D1 control (paired with a visible conftest, so the cell is not green by finding nothing at all): a dot-directory (a venv, a tool cache, .git) is not part of the tree the rule walks. Mutation: a walk that enters them turns this red."""
    root = _repo(tmp_path, {".venv/pkg/conftest.py": "", ".cache/pytest.ini": "", "sub/conftest.py": ""})
    report = cc.check(root)
    assert list(report.undeclared_inputs) == ["sub/conftest.py"], report.undeclared_inputs  # the visible one only


# ---------------------------------------------------------------------------------------------------------------------------------------
# D2: dependency specs named after -r.
# ---------------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "step",
    [
        "pip install -r requirements/new.txt",
        "pip install --requirement requirements/new.txt",
        "pip install --requirement=requirements/new.txt",
        "pip install --no-cache-dir -r requirements/new.txt",
    ],
)
def test_d2_a_planted_requirements_file_is_undeclared_in_every_spelling(tmp_path, monkeypatch, step):
    """D2, two-sided. Mutation: a spelling the rule misses (the `--requirement=` form above all) turns that case red."""
    root = _repo(tmp_path, {"requirements/new.txt": "flask\n"}, run_lines=("python3 tools/gate.py", step))
    report = cc.check(root)
    found = _undeclared(report, "D2")
    assert list(found) == ["requirements/new.txt"], report.undeclared_inputs
    (rule, where), = found["requirements/new.txt"]
    assert where.startswith("w.yml:"), where  # the workflow and its line
    assert _exit(root) == 1
    _declare(monkeypatch, "requirements/new.txt", cls="dependency-spec")
    assert not cc.check(root).undeclared_inputs
    assert _exit(root) == 0


def test_d2_a_dash_r_whose_value_is_not_a_file_is_not_a_requirement(tmp_path):
    """D2 control: `jq -r .state` and `read -r line` carry -r with no file. Mutation: a rule that takes any word after -r turns this red."""
    root = _repo(
        tmp_path,
        {"requirements/new.txt": ""},
        run_lines=("python3 tools/gate.py", "echo x | jq -r .state", "while read -r line; do :; done", "pip install -r requirements/new.txt"),
    )
    assert list(cc.check(root).undeclared_inputs) == ["requirements/new.txt"]  # the real one, and only it


# ---------------------------------------------------------------------------------------------------------------------------------------
# D3: code loaded by path.
# ---------------------------------------------------------------------------------------------------------------------------------------
_LOADER = (
    "import importlib.util\n"
    "from pathlib import Path\n"
    "here = Path(__file__).resolve().parent\n"
    'spec = importlib.util.spec_from_file_location("m", here / "loaded_x.py")\n'
)


def test_d3_a_domain_script_that_loads_a_sibling_by_path_must_declare_or_exempt_it(tmp_path, monkeypatch):
    """D3, the cell the issue names. Mutation: load calls not detected turns the first assertion red; an exemption ignored turns the second red;
    a stale exemption not reported turns the third red."""
    root = _repo(tmp_path, {"tools/gate.py": _LOADER, "tools/loaded_x.py": "X = 1\n"})
    report = cc.check(root)
    assert list(_undeclared(report, "D3")) == ["tools/loaded_x.py"], report.undeclared_inputs
    assert _exit(root) == 1
    # exempted: green
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {("tools/gate.py", "loaded_x.py"): "named but never loaded"})
    report = cc.check(root)
    assert not report.undeclared_inputs and not report.stale_input_exemptions
    assert _exit(root) == 0
    # declared: green too
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})
    _declare(monkeypatch, "tools/loaded_x.py", cls="loaded-by-path")
    assert not cc.check(root).undeclared_inputs
    assert _exit(root) == 0


def test_d3_a_stale_exemption_is_reported_and_exits_1(tmp_path, monkeypatch):
    """D3. An exemption whose (script, literal) no longer appears in a load-calling domain script is stale. Mutation: not reported turns this red."""
    root = _repo(tmp_path, {"tools/gate.py": _LOADER, "tools/loaded_x.py": "X = 1\n"})
    monkeypatch.setattr(
        cc, "GATE_INPUT_EXEMPTIONS", {("tools/gate.py", "loaded_x.py"): "named but never loaded", ("tools/gate.py", "nope.py"): "gone since"}
    )
    report = cc.check(root)
    assert report.stale_input_exemptions == [("tools/gate.py", "nope.py")], report.stale_input_exemptions
    assert _exit(root) == 1


def test_d3_a_load_in_a_domain_test_file_is_out_of_scope_and_one_in_a_non_test_script_is_not(tmp_path):
    """D3 scope, two-sided (ruling: a test file that loads a helper by path is a Known limit). Mutation: D3 applied to test files turns the first
    assertion red; D3 off turns the second red."""
    loader = 'import runpy\nrunpy.run_path("tools/loaded_x.py")\n'
    root = _repo(
        tmp_path,
        {"tests/test_dom.py": loader, "tools/loaded_x.py": ""},
        run_lines=("python3 tools/gate.py", "python3 -m pytest tests/test_dom.py"),
    )
    assert not cc.check(root).undeclared_inputs  # the test file's load is not scanned
    root2 = _repo(
        tmp_path / "nontest",
        {"tests/test_dom.py": loader, "tools/gate.py": loader, "tools/loaded_x.py": ""},
        run_lines=("python3 tools/gate.py", "python3 -m pytest tests/test_dom.py"),
    )
    found = _undeclared(cc.check(root2), "D3")
    assert list(found) == ["tools/loaded_x.py"] and [w.split(":")[0] for _r, w in found["tools/loaded_x.py"]] == ["tools/gate.py"], found


def test_d3_a_literal_resolving_to_a_file_already_in_the_5000_domain_is_green(tmp_path):
    """D3. A file a workflow already runs is already required to be owned, so naming it is not a new input; one the workflows do not run is.
    Mutation: reporting domain files too turns the first assertion red; dropping the rule turns the second red."""
    loader = 'import runpy\nrunpy.run_path("other.py")\nrunpy.run_path("loaded_x.py")\n'
    root = _repo(tmp_path, {"tools/gate.py": loader, "tools/other.py": "", "tools/loaded_x.py": ""}, run_lines=("python3 tools/gate.py", "python3 tools/other.py"))
    assert list(_undeclared(cc.check(root), "D3")) == ["tools/loaded_x.py"]  # other.py (run by a workflow) passes; loaded_x.py does not


def test_d3_the_same_literal_in_a_script_with_no_load_call_is_green(tmp_path):
    """D3 control. Mutation: a rule that reads every .py literal of every domain script turns this red."""
    root = _repo(tmp_path, {"tools/gate.py": 'SKIP = ("loaded_x.py",)\n', "tools/loaded_x.py": "X = 1\n"})
    assert not cc.check(root).undeclared_inputs
    assert _exit(root) == 0
    loading = _repo(tmp_path / "loading", {"tools/gate.py": _LOADER, "tools/loaded_x.py": "X = 1\n"})  # the paired red side, same literal
    assert list(cc.check(loading).undeclared_inputs) == ["tools/loaded_x.py"]


@pytest.mark.parametrize(
    "load",
    [
        'import runpy\nrunpy.run_path("loaded_x.py")\n',
        'from runpy import run_path\nrun_path("loaded_x.py")\n',
        'from importlib.machinery import SourceFileLoader\nSourceFileLoader("m", "loaded_x.py")\n',
        'import importlib.util\nimportlib.util.spec_from_file_location("m", "loaded_x.py")\n',
    ],
)
def test_d3_every_load_call_form_is_detected(tmp_path, load):
    """D3. Mutation: a call form left out of the detector turns that case red."""
    root = _repo(tmp_path, {"tools/gate.py": load, "tools/loaded_x.py": ""})
    assert list(_undeclared(cc.check(root), "D3")) == ["tools/loaded_x.py"]


@pytest.mark.parametrize(
    "literal,target,unique",
    [
        ("tools/loaded_x.py", "tools/loaded_x.py", True),  # exactly as a repo path
        ("loaded_x.py", "tools/loaded_x.py", True),  # relative to the script's directory
        ("deep/loaded_x.py", "src/pkg/deep/loaded_x.py", True),  # by a unique suffix among repo .py files
        ("deep/loaded_x.py", None, False),  # two suffix matches: not unique, so not resolved, so not reported (a known limit)
    ],
)
def test_d3_literal_resolution(tmp_path, literal, target, unique):
    """D3. The three ways a literal resolves to a repo file. Mutation: a resolution form dropped turns that case red."""
    files = {"tools/gate.py": f'import runpy\nrunpy.run_path("{literal}")\n'}
    if unique:
        files[target] = ""
    else:
        files["src/pkg/deep/loaded_x.py"] = ""
        files["src/other/deep/loaded_x.py"] = ""
    root = _repo(tmp_path, files)
    found = list(_undeclared(cc.check(root), "D3"))
    assert found == ([target] if unique else [])
    if not unique:  # paired with a unique match in the same repo, so the cell is not green by finding nothing at all
        (root / "src/third/solo.py").parent.mkdir(parents=True)
        (root / "src/third/solo.py").write_text("")
        (root / "tools/gate.py").write_text('import runpy\nrunpy.run_path("third/solo.py")\n')
        assert list(_undeclared(cc.check(root), "D3")) == ["src/third/solo.py"]


# ---------------------------------------------------------------------------------------------------------------------------------------
# D4: test helpers, two-sided.
# ---------------------------------------------------------------------------------------------------------------------------------------
_D4_FILES = {
    "tests/test_dom.py": "from tools import gate\nimport _helper_a\n",  # a domain test file: the workflow runs it. `tools.gate` is product code.
    "tests/_helper_a.py": "import _helper_c\n",
    "tests/_helper_c.py": "VALUE = 1\n",
    "tests/test_other.py": "import _helper_b\n",  # no workflow runs this one
    "tests/_helper_b.py": "VALUE = 2\n",
}
_D4_RUN = ("python3 tools/gate.py", "python3 -m pytest tests/test_dom.py")


def test_d4_a_helper_a_domain_test_imports_is_red_and_one_only_a_non_domain_test_imports_stays_green(tmp_path, monkeypatch):
    """D4, two-sided, with the transitive case. Mutation: the rule applied to non-domain tests turns the `_helper_b` assertion red; helpers not
    followed turns the `_helper_c` assertion red; the rule off turns the first red."""
    root = _repo(tmp_path, _D4_FILES, run_lines=_D4_RUN)
    report = cc.check(root)
    found = _undeclared(report, "D4")
    assert sorted(found) == ["tests/_helper_a.py", "tests/_helper_c.py"], report.undeclared_inputs
    assert "tests/_helper_b.py" not in report.undeclared_inputs
    assert found["tests/_helper_a.py"][0][1] == "tests/test_dom.py:2"
    assert found["tests/_helper_c.py"][0][1] == "tests/_helper_a.py:1"  # found through the helper that imports it
    assert "tools/gate.py" not in report.undeclared_inputs  # product code outside tests/ is out of scope by the ruling
    assert _exit(root) == 1
    _declare(monkeypatch, "tests/_helper_a.py", "tests/_helper_c.py")
    report = cc.check(root)
    assert not report.undeclared_inputs and "tests/_helper_b.py" not in report.undeclared_inputs
    assert _exit(root) == 0


@pytest.mark.parametrize(
    "import_line",
    [
        "import _h",
        "from _h import VALUE",
        "from tests import _h",
        "import tests._h",
        "from tests._h import VALUE",
        "from . import _h",
        "from ._h import VALUE",
        "def f():\n    import _h",
    ],
)
def test_d4_every_import_form_resolves(tmp_path, import_line):
    """D4. Mutation: an import form the resolver misses (a relative import, a `from <package> import <module>`, an import inside a function) turns that case red."""
    root = _repo(
        tmp_path,
        {"tests/test_dom.py": import_line + "\n", "tests/_h.py": "VALUE = 1\n"},
        run_lines=("python3 tools/gate.py", "python3 -m pytest tests/test_dom.py"),
    )
    assert list(_undeclared(cc.check(root), "D4")) == ["tests/_h.py"]


def test_d4_forum_tests_are_in_scope_and_helper_imports_follow_only_within_the_test_dirs(tmp_path):
    """D4. src/forum/tests/ helpers are covered; a helper that imports product code does not drag that code in. Mutation: following imports
    outside tests/ and src/forum/tests/ turns the second assertion red."""
    root = _repo(
        tmp_path,
        {
            "src/forum/tests/test_f.py": "import fhelper\n",
            "src/forum/tests/fhelper.py": "from forum import server\n",
            "src/forum/server.py": "import not_a_test_helper\n",
            "src/forum/not_a_test_helper.py": "",
        },
        run_lines=("python3 tools/gate.py", "python3 -m pytest src/forum/tests/test_f.py"),
    )
    assert list(_undeclared(cc.check(root), "D4")) == ["src/forum/tests/fhelper.py"]


def test_d4_a_conftest_or_test_module_is_not_a_helper(tmp_path):
    """D4. Modules named test_*.py or conftest.py are test modules, not helpers. Mutation: treating them as helpers turns this red."""
    root = _repo(
        tmp_path,
        {
            "tests/test_dom.py": "import conftest\nimport test_sibling\nimport _real_helper\n",
            "tests/test_sibling.py": "",
            "tests/conftest.py": "",
            "tests/_real_helper.py": "",
        },
        run_lines=("python3 tools/gate.py", "python3 -m pytest tests/test_dom.py"),
    )
    assert list(_undeclared(cc.check(root), "D4")) == ["tests/_real_helper.py"]  # the helper only, neither test module


# ---------------------------------------------------------------------------------------------------------------------------------------
# T1: the failure text.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_t1_the_failure_text_names_the_cost_and_the_way_to_argue_it(tmp_path, monkeypatch, capsys):
    """T1. An undeclared file and an unowned declared file both say: declaring means every later change needs a code-owner approval; a
    contributor who thinks that cost is wrong can argue for an exemption on #5007. Mutation: the text without those words turns this red."""
    root = _repo(tmp_path, _D4_FILES, run_lines=_D4_RUN)
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert "tests/_helper_a.py" in out and "tests/test_dom.py:2" in out and "D4" in out, out
    assert "code-owner approval" in out, out
    assert "#5007" in out, out
    assert f"/tests/_helper_a.py {OWNERS}" in out, out  # the line to add
    # an unowned declared file says it too
    root2 = _repo(tmp_path / "second", {"lonely/data.txt": "x\n"})
    _declare(monkeypatch, "lonely/data.txt", cls="baseline")
    assert _exit(root2) == 1
    out2 = capsys.readouterr().out
    assert "lonely/data.txt" in out2 and "code-owner approval" in out2 and "#5007" in out2, out2
    assert f"/lonely/data.txt {OWNERS}" in out2, out2
