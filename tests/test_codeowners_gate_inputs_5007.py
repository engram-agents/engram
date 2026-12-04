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

G1  The real tree, with the real constants: the check exits 0, GATE_INPUTS is exactly the 15 paths listed below, each exists, D1 to D4 find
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
import os
import re
import sys
import time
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
    "GATE_INPUT_D1_EXEMPTIONS": dict(getattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {})),
}

# The 15 files, as a literal: the design owner's 14, plus `tools/scan-leaks.py`, the 15th, which came from the round-2 symlink class fix (a link a domain
# script loads by path is a gate input as well as its target). Adding another is a decision, so it is a test edit.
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
    "tools/scan-leaks.py": "loaded-by-path",
}


@pytest.fixture(autouse=True)
def _blank_declarations(monkeypatch):
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {}, raising=False)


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
def test_g1_real_tree_declares_the_15_files_and_every_rule_is_quiet(monkeypatch, capsys):
    """G1. Mutation: a rule that over-reports on the real tree, a 15th declared path, a missing one, or a wrong class turns this red."""
    monkeypatch.setattr(cc, "GATE_INPUTS", dict(_REAL["GATE_INPUTS"]))
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", dict(_REAL["GATE_INPUT_EXEMPTIONS"]))
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", dict(_REAL["DIRECTORY_INVOCATIONS"]))
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", dict(_REAL["GATE_INPUT_D1_EXEMPTIONS"]), raising=False)
    assert set(cc.GATE_INPUTS) == set(EXPECTED_GATE_INPUTS), (
        f"GATE_INPUTS differs from the 15 declared files: extra {sorted(set(cc.GATE_INPUTS) - set(EXPECTED_GATE_INPUTS))}, "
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
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", dict(_REAL["GATE_INPUT_D1_EXEMPTIONS"]), raising=False)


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


def test_g1c_the_real_scan_leaks_link_declaration_is_live(monkeypatch):
    """G1c (round 2, the 15th declared input). `tools/scan-leaks.py` is a link to src/engram/tools/scan-leaks.py that name_leak_warn.py loads by
    path; the target is already in the #5000 domain, the link path is not. Removing the declaration makes the real-tree check red with exactly
    that link path undeclared, found by D3 through name_leak_warn.py, and the target recorded as its real file. Mutation: a rule that drops the
    link path of a found link (target only) turns this red, as does D3 skipping a link whose target is in the domain."""
    link, target = "tools/scan-leaks.py", "src/engram/tools/scan-leaks.py"
    _real_constants(monkeypatch)
    assert cc.check(ROOT).symlinks.get(link) == target
    monkeypatch.setattr(cc, "GATE_INPUTS", {k: v for k, v in _REAL["GATE_INPUTS"].items() if k != link})
    report = cc.check(ROOT)
    assert list(report.undeclared_inputs) == [link], report.undeclared_inputs
    assert report.undeclared_inputs[link][0][0] == "D3" and report.undeclared_inputs[link][0][1].startswith("tools/name_leak_warn.py:")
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


@pytest.mark.parametrize("name", ["pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml"])
def test_d1_the_four_config_names_count_only_at_the_repo_root(tmp_path, name):
    """D1 (round 2). pytest reads these four from its rootdir, the repo root; a nested one is test data, not configuration. Paired: the same
    name at the root is red, and a nested conftest.py beside it is red. Mutation: the four names found at any depth turns the nested
    assertion red; the root dropped from the rule turns the root assertion red."""
    root = _repo(tmp_path, {f"tests/data/{name}": "", f"{name}": "", "tests/data/sample/conftest.py": ""})
    assert sorted(_undeclared(cc.check(root), "D1")) == sorted([name, "tests/data/sample/conftest.py"])


def test_d1_a_conftest_counts_at_any_depth(tmp_path):
    """D1. pytest reads a conftest.py from every collected directory. Mutation: conftest.py limited to the root turns this red."""
    root = _repo(tmp_path, {"conftest.py": "", "a/b/conftest.py": ""})
    assert sorted(_undeclared(cc.check(root), "D1")) == ["a/b/conftest.py", "conftest.py"]


def test_d1_an_exempted_fixture_conftest_is_green_and_an_unexempted_one_is_red(tmp_path, monkeypatch):
    """D1 exemptions (round 2): GATE_INPUT_D1_EXEMPTIONS maps a path to a reason, for a conftest.py that is test data. Mutation: the dict ignored
    turns the green side red; every conftest exempted turns the red side green."""
    root = _repo(tmp_path, {"tests/data/fx/conftest.py": "", "sub/conftest.py": ""})
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {"tests/data/fx/conftest.py": "a fixture the conftest tests read"}, raising=False)
    report = cc.check(root)
    assert list(_undeclared(report, "D1")) == ["sub/conftest.py"], report.undeclared_inputs  # the exempted one is not found, the other is
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {}, raising=False)
    assert sorted(_undeclared(cc.check(root), "D1")) == ["sub/conftest.py", "tests/data/fx/conftest.py"]


def test_d1_a_stale_exemption_is_red(tmp_path, monkeypatch):
    """D1 exemptions. An entry naming no conftest.py in the tree is stale and the check exits 1. Mutation: stale entries not reported turns this red."""
    root = _repo(tmp_path, {"tests/data/fx/conftest.py": ""})
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {"tests/data/fx/conftest.py": "live"}, raising=False)
    assert _exit(root) == 0  # control: the live entry is green
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {"tests/data/fx/conftest.py": "live", "tests/data/gone/conftest.py": "stale"}, raising=False)
    report = cc.check(root)
    assert getattr(report, "stale_d1_exemptions", None) == ["tests/data/gone/conftest.py"], getattr(report, "stale_d1_exemptions", None)
    assert _exit(root) == 1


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


# =======================================================================================================================================
# Round 2 (review of the first round on this PR).
# =======================================================================================================================================
def _link(root: Path, rel: str, target: str) -> None:
    """A symlink at `rel` whose text is `target` (relative to the link's directory, or absolute)."""
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, root / rel)


# ---------------------------------------------------------------------------------------------------------------------------------------
# D2 restricted to pip installs.
# ---------------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("false_red", ["cp -r README.md /tmp/out", "[ -r CLAUDE.md ]", "sort -r LICENSE"])
def test_d2_a_dash_r_of_a_non_pip_command_is_not_a_requirement(tmp_path, false_red):
    """D2 (round 2), the false reds: `-r` of cp, test and sort names an existing repo file and must not turn the gate red. Paired with a real
    pip line so the cell is not green by finding nothing. Mutation: -r read in every command turns this red."""
    root = _repo(
        tmp_path,
        {"requirements/new.txt": "", "README.md": "", "CLAUDE.md": "", "LICENSE": ""},
        run_lines=("python3 tools/gate.py", false_red, "pip install -r requirements/new.txt"),
    )
    assert list(cc.check(root).undeclared_inputs) == ["requirements/new.txt"]


_PIP_COMMANDS = [
    "pip install",
    "pip3 install",
    "python -m pip install",
    "python3 -m pip install",
    "uv pip install",
    "sudo pip install",
    "FOO=1 pip3 install",
    "sudo env X=1 python3 -m pip install --quiet",
    '"$VENV/bin/pip" install',
]
_REQ_FLAGS = ["-r {f}", "--requirement {f}", "--requirement={f}", "--no-cache-dir -r {f}"]


@pytest.mark.parametrize("flag", _REQ_FLAGS)
@pytest.mark.parametrize("pip", _PIP_COMMANDS)
def test_d2_every_pip_install_form_with_every_flag_form_is_red_when_undeclared(tmp_path, pip, flag):
    """D2 (round 2). Each pip install spelling, with each requirement flag spelling, finds an undeclared file. Mutation: a spelling dropped from the
    pip detector turns that case red."""
    root = _repo(tmp_path, {"requirements/new.txt": ""}, run_lines=("python3 tools/gate.py", f"{pip} {flag.format(f='requirements/new.txt')}"))
    assert list(_undeclared(cc.check(root), "D2")) == ["requirements/new.txt"]


def test_d2_a_pip_command_that_is_not_an_install_reads_no_requirement(tmp_path):
    """D2 control. `pip download -r` is not an install. Mutation: any pip command read as an install turns this red."""
    root = _repo(tmp_path, {"requirements/new.txt": ""}, run_lines=("python3 tools/gate.py", "pip download -r requirements/new.txt"))
    assert not cc.check(root).undeclared_inputs


# ---------------------------------------------------------------------------------------------------------------------------------------
# D4 seeded with conftest files.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_d4_a_helper_imported_only_by_a_conftest_is_red(tmp_path):
    """D4 (round 2): a conftest loads for every test under it, so what it imports is a gate input. The helper is reached from `tests/conftest.py`
    alone (no test file imports it). Paired with a helper only a non-domain test imports, which stays green. Mutation: D4 seeded with test files
    alone turns the first assertion red."""
    root = _repo(
        tmp_path,
        {
            "tests/conftest.py": "import _cf_helper\n",
            "tests/_cf_helper.py": "V = 1\n",
            "tests/test_other.py": "import _only_other\n",
            "tests/_only_other.py": "",
        },
    )
    found = _undeclared(cc.check(root), "D4")
    assert list(found) == ["tests/_cf_helper.py"], found
    assert found["tests/_cf_helper.py"] == [("D4", "tests/conftest.py:1")]


def test_d4_an_exempted_fixture_conftest_does_not_seed_the_walk(tmp_path, monkeypatch):
    """D4. A conftest.py exempted from D1 as test data is not loaded as configuration, so its imports are not followed. Paired with a live
    conftest, so the cell is not green by finding nothing. Mutation: exempted conftests seeding D4 turns this red."""
    root = _repo(
        tmp_path,
        {"tests/data/fx/conftest.py": "import _fx_helper\n", "tests/_fx_helper.py": "", "tests/conftest.py": "import _live\n", "tests/_live.py": ""},
    )
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {"tests/data/fx/conftest.py": "test data"}, raising=False)
    assert list(_undeclared(cc.check(root), "D4")) == ["tests/_live.py"]


# ---------------------------------------------------------------------------------------------------------------------------------------
# D3: aliased load calls, and sibling scripts run by subprocess.
# ---------------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "load",
    [
        'from importlib.util import spec_from_file_location as sfl\nsfl("m", "loaded_x.py")\n',
        'import importlib.util as iu\niu.spec_from_file_location("m", "loaded_x.py")\n',
        'from runpy import run_path as rp\nrp("loaded_x.py")\n',
        'import runpy as r\nr.run_path("loaded_x.py")\n',
        'from importlib.machinery import SourceFileLoader as L\nL("m", "loaded_x.py")\n',
    ],
)
def test_d3_an_aliased_load_call_is_detected(tmp_path, load):
    """D3 (round 2), aliases resolved from the file's own imports. Mutation: aliases not resolved turns the `as` cases red."""
    root = _repo(tmp_path, {"tools/gate.py": load, "tools/loaded_x.py": ""})
    assert list(_undeclared(cc.check(root), "D3")) == ["tools/loaded_x.py"]


def test_d3_an_alias_of_something_that_is_not_a_load_call_is_green(tmp_path):
    """D3 control: the alias resolves to its real name, so `join as sfl` is not a load call. Mutation: alias names matched by spelling alone turns
    this red."""
    root = _repo(
        tmp_path,
        {"tools/gate.py": 'from os.path import join as sfl\nsfl("a", "loaded_x.py")\n', "tools/loaded_x.py": ""},
    )
    assert not cc.check(root).undeclared_inputs


_RUN_FORMS = [
    'import subprocess, sys\nsubprocess.run([sys.executable, "loaded_x.py"])\n',
    'import subprocess, sys\nfrom pathlib import Path\nhere = Path(__file__).parent\nsubprocess.run([sys.executable, str(here / "loaded_x.py")])\n',
    'import subprocess\nsubprocess.call(["python3", "loaded_x.py"])\n',
    'import subprocess\nsubprocess.check_call(["python3", "loaded_x.py"])\n',
    'import subprocess\nsubprocess.check_output(["python3", "loaded_x.py"])\n',
    'import subprocess\nsubprocess.Popen(["python3", "loaded_x.py"])\n',
    'import subprocess as sp\nsp.run(["python3", "loaded_x.py"])\n',
    'from subprocess import run\nrun(["python3", "loaded_x.py"])\n',
    'from subprocess import check_output as co\nco(["python3", "loaded_x.py"])\n',
    'import os\nos.system("loaded_x.py")\n',
    'import os\nos.execv("/usr/bin/python3", ["python3", "loaded_x.py"])\n',
    'import os\nos.execvp("python3", ["python3", "loaded_x.py"])\n',
    'import subprocess\nsubprocess.run(["bash", "loaded_x.sh"])\n',
]


@pytest.mark.parametrize("run", _RUN_FORMS)
def test_d3_a_sibling_script_run_by_subprocess_is_red(tmp_path, run):
    """D3 (round 2): a domain script that RUNS another repo script is as dependent on it as one that loads it. Mutation: a run form left out of the
    detector turns that case red."""
    target = "tools/loaded_x.sh" if ".sh" in run else "tools/loaded_x.py"
    root = _repo(tmp_path, {"tools/gate.py": run, target: ""})
    found = _undeclared(cc.check(root), "D3")
    assert list(found) == [target], found
    assert found[target][0][1].startswith("tools/gate.py:")


def test_d3_only_the_literals_inside_a_run_call_count(tmp_path):
    """D3, two-sided. A script that runs git and holds a list of file names elsewhere is green: only a run call's own arguments are read (a load
    call reads the whole file, a run call does not). The same literal moved into the call's arguments is red. Mutation: every literal of a file with
    a run call read turns the first assertion red; run calls not read turns the second red."""
    quiet = 'import subprocess\nSKIP = ("loaded_x.py",)\nsubprocess.run(["git", "status"])\nprint("loaded_x.py")\n'
    root = _repo(tmp_path, {"tools/gate.py": quiet, "tools/loaded_x.py": ""})
    assert not cc.check(root).undeclared_inputs
    loud = 'import subprocess\nSKIP = ("other.py",)\nsubprocess.run(["python3", "loaded_x.py"])\n'
    root2 = _repo(tmp_path / "loud", {"tools/gate.py": loud, "tools/loaded_x.py": ""})
    assert list(_undeclared(cc.check(root2), "D3")) == ["tools/loaded_x.py"]


def test_d3_a_run_literal_in_the_5000_domain_declared_or_exempted_is_green(tmp_path, monkeypatch):
    """D3 run calls take the same three ways out as load calls: already in the #5000 domain, declared, or exempted. Mutation: any one way not
    honoured for run calls turns that step red."""
    run = 'import subprocess\nsubprocess.run(["python3", "loaded_x.py"])\n'
    files = {"tools/gate.py": run, "tools/loaded_x.py": ""}
    root = _repo(tmp_path, files)
    assert _exit(root) == 1  # control
    domain = _repo(tmp_path / "domain", files, run_lines=("python3 tools/gate.py", "python3 tools/loaded_x.py"))
    assert not cc.check(domain).undeclared_inputs
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {("tools/gate.py", "loaded_x.py"): "run only to print its help"})
    assert _exit(root) == 0
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})
    _declare(monkeypatch, "tools/loaded_x.py", cls="loaded-by-path")
    assert _exit(root) == 0


# ---------------------------------------------------------------------------------------------------------------------------------------
# Symlinks, as a class: the link path plus its real target.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _s1(tmp_path: Path, rules=("/tools/", "/tests/")) -> Path:
    """The parent's case: tests/_link_helper.py is a symlink to src/engram/_real_helper.py, and a domain test imports it. src/ is not owned."""
    root = _repo(tmp_path, {"tests/test_dom.py": "import _link_helper\n", "src/engram/_real_helper.py": "V = 1\n"}, run_lines=_D4_RUN, codeowners_rules=rules)
    _link(root, "tests/_link_helper.py", "../src/engram/_real_helper.py")
    return root


def test_s1_a_symlinked_test_helper_is_red_and_the_printed_remedy_for_the_link_alone_stays_red(tmp_path, monkeypatch, capsys):
    """Symlinks, D4: the parent's exact case. The link path is a found helper and so is its real target, printed `(via <link>)`. Declaring the
    link alone stays red, a declared target no rule owns stays red, and owning it is green. Control: a regular helper in the same place is red
    for itself only. Mutation: a resolver that skips symlinked candidates turns the first assertion red (exit 0); the target not added turns the
    second red; the target ownership not checked turns the fourth red."""
    root = _s1(tmp_path)
    report = cc.check(root)
    assert sorted(_undeclared(report, "D4")) == ["src/engram/_real_helper.py", "tests/_link_helper.py"], report.undeclared_inputs
    assert report.symlinks.get("tests/_link_helper.py") == "src/engram/_real_helper.py"
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert "src/engram/_real_helper.py" in out and "(via tests/_link_helper.py)" in out, out
    _declare(monkeypatch, "tests/_link_helper.py")  # the remedy for the link alone: declared, and /tests/ owns it
    assert list(cc.check(root).undeclared_inputs) == ["src/engram/_real_helper.py"]
    assert _exit(root) == 1
    _declare(monkeypatch, "tests/_link_helper.py", "src/engram/_real_helper.py")  # declared, but no rule owns src/
    report = cc.check(root)
    assert not report.undeclared_inputs and [u[0] for u in report.uncovered] == ["src/engram/_real_helper.py"], report.uncovered
    assert _exit(root) == 1
    owned = _s1(tmp_path / "owned", rules=("/tools/", "/tests/", "/src/"))
    assert not cc.check(owned).uncovered and not cc.check(owned).undeclared_inputs
    assert _exit(owned) == 0
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    regular = _repo(tmp_path / "regular", {"tests/test_dom.py": "import _link_helper\n", "tests/_link_helper.py": ""}, run_lines=_D4_RUN)
    assert list(cc.check(regular).undeclared_inputs) == ["tests/_link_helper.py"] and not cc.check(regular).symlinks


def test_s2_a_symlinked_conftest_is_found_with_its_target_and_a_declared_link_needs_its_target_owned(tmp_path, monkeypatch, capsys):
    """Symlinks, D1 and declared inputs. A conftest.py that is a link: the link and its target are both undeclared. A DECLARED link (a baseline
    here, which no drift rule finds) whose target no rule owns is reported with the line to add, `(via <link>)`; owning the target is green.
    Mutation: D1 not following the link turns the first assertion red; a declared link's target not checked turns the second red."""
    root = _repo(tmp_path, {"vendor/real_conftest.py": ""})
    _link(root, "sub/conftest.py", "../vendor/real_conftest.py")
    assert sorted(_undeclared(cc.check(root), "D1")) == ["sub/conftest.py", "vendor/real_conftest.py"]
    base = _repo(tmp_path / "base", {"vendor/real.txt": "x\n"}, codeowners_rules=("/tools/", "/data/"))
    _link(base, "data/baseline.txt", "../vendor/real.txt")
    _declare(monkeypatch, "data/baseline.txt", cls="baseline")
    report = cc.check(base)
    assert [u[0] for u in report.uncovered] == ["vendor/real.txt"], report.uncovered
    assert _exit(base) == 1
    assert "vendor/real.txt" in capsys.readouterr().out
    owned = _repo(tmp_path / "owned", {"vendor/real.txt": "x\n"}, codeowners_rules=("/tools/", "/data/", "/vendor/"))
    _link(owned, "data/baseline.txt", "../vendor/real.txt")
    assert _exit(owned) == 0
    plain = _repo(tmp_path / "plain", {"data/baseline.txt": "x\n"}, codeowners_rules=("/tools/", "/data/"))
    assert _exit(plain) == 0  # control: a regular declared file, unchanged


def test_s3_a_symlinked_requirements_file_is_found_with_its_target(tmp_path, monkeypatch):
    """Symlinks, D2: a `-r` file that is a link. Both are undeclared; declaring both is green. Control: a regular `-r` file is found alone.
    Mutation: the link followed to nothing, or the target not added, turns the first assertion red."""
    root = _repo(
        tmp_path,
        {"vendor/real.txt": "flask\n"},
        run_lines=("python3 tools/gate.py", "pip install -r requirements/link.txt"),
        codeowners_rules=("/tools/", "/requirements/", "/vendor/"),
    )
    _link(root, "requirements/link.txt", "../vendor/real.txt")
    report = cc.check(root)
    assert sorted(_undeclared(report, "D2")) == ["requirements/link.txt", "vendor/real.txt"], report.undeclared_inputs
    _declare(monkeypatch, "requirements/link.txt", "vendor/real.txt", cls="dependency-spec")
    assert _exit(root) == 0
    regular = _repo(tmp_path / "regular", {"requirements/link.txt": ""}, run_lines=("python3 tools/gate.py", "pip install -r requirements/link.txt"))
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    assert list(_undeclared(cc.check(regular), "D2")) == ["requirements/link.txt"] and not cc.check(regular).symlinks


def test_s4_a_d3_literal_matching_only_a_link_name_resolves_through_the_link(tmp_path):
    """Symlinks, D3: the suffix-match list holds links. `pkg/linked_x.py` matches the link `src/pkg/linked_x.py` alone (its target has another
    name), so the link and its target are both found. Control: the same literal against a regular file finds that file alone. A link and its real
    target that share a basename are one match, not two. Mutation: links left out of the suffix list turns the first assertion red; counting a
    link and its target as two matches turns the third red."""
    gate = 'import runpy\nrunpy.run_path("pkg/linked_x.py")\n'
    root = _repo(tmp_path, {"tools/gate.py": gate, "real/target_y.py": ""})
    _link(root, "src/pkg/linked_x.py", "../../real/target_y.py")
    assert sorted(_undeclared(cc.check(root), "D3")) == ["real/target_y.py", "src/pkg/linked_x.py"]
    regular = _repo(tmp_path / "regular", {"tools/gate.py": gate, "src/pkg/linked_x.py": ""})
    assert list(_undeclared(cc.check(regular), "D3")) == ["src/pkg/linked_x.py"]
    pair = _repo(tmp_path / "pair", {"tools/gate.py": gate, "other/pkg/linked_x.py": ""})
    _link(pair, "src/pkg/linked_x.py", "../../other/pkg/linked_x.py")
    assert sorted(_undeclared(cc.check(pair), "D3")) == ["other/pkg/linked_x.py"]  # the real file is the one match; no ambiguity


def _unresolved_repo(tmp_path: Path, form: str, kind: str) -> tuple[Path, str]:
    """A repo whose `form` input is a symlink that leaves the repo ('outside') or points at nothing ('dangling'). Returns (root, the link path)."""
    root = tmp_path / "repo"
    outside = tmp_path / "outside" / "real.py"
    outside.parent.mkdir(parents=True)
    outside.write_text("")
    target = str(outside) if kind == "outside" else "nowhere_at_all.py"
    if form == "D1":
        _repo(root)
        rel = "sub/conftest.py"
    elif form == "D2":
        _repo(root, run_lines=("python3 tools/gate.py", "pip install -r requirements/link.txt"))
        rel = "requirements/link.txt"
    elif form == "D3":
        _repo(root, {"tools/gate.py": 'import runpy\nrunpy.run_path("tools/lk.py")\n'})
        rel = "tools/lk.py"
    else:
        _repo(root, {"tests/test_dom.py": "import _lk\n"}, run_lines=_D4_RUN)
        rel = "tests/_lk.py"
    _link(root, rel, target)
    return root, rel


@pytest.mark.parametrize("kind", ["outside", "dangling"])
@pytest.mark.parametrize("form", ["D1", "D2", "D3", "D4"])
def test_s5_a_link_out_of_the_repo_or_to_nothing_is_unresolved(tmp_path, form, kind, capsys):
    """Symlinks: out-of-repo and dangling links are UNRESOLVED, as #5000 does for references: reported, exit 1, never dropped. Mutation: such a
    link skipped or accepted turns that case red."""
    root, rel = _unresolved_repo(tmp_path, form, kind)
    report = cc.check(root)
    assert rel in report.unresolved, (report.unresolved, report.undeclared_inputs)
    assert _exit(root) == 1
    assert "UNRESOLVED" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["outside", "dangling"])
def test_s5_a_declared_link_out_of_the_repo_or_to_nothing_is_unresolved(tmp_path, monkeypatch, kind, capsys):
    """Symlinks, declared inputs: a DECLARED path that is a link out of the repo or to nothing is UNRESOLVED (not stale, not silently fine), exit
    1. Mutation: the declared-path resolution skipped turns the dangling case red."""
    root = tmp_path / "repo"
    outside = tmp_path / "outside" / "real.txt"
    outside.parent.mkdir(parents=True)
    outside.write_text("")
    _repo(root)
    rel = "data/baseline.txt"  # a name no drift rule looks at, so only the declaration can report it
    _link(root, rel, str(outside) if kind == "outside" else "nowhere_at_all.txt")
    _declare(monkeypatch, rel, cls="baseline")
    report = cc.check(root)
    assert rel in report.unresolved and rel not in report.stale_inputs, (report.unresolved, report.stale_inputs)
    assert _exit(root) == 1


@pytest.mark.parametrize("form", ["D1", "D2", "D3", "D4"])
def test_s5_control_a_regular_file_in_the_same_place_is_found_not_unresolved(tmp_path, form):
    """Symlinks, control for the S5 forms: the same input as a regular file is an undeclared input and nothing is unresolved."""
    root, rel = _unresolved_repo(tmp_path, form, "dangling")
    (root / rel).unlink()
    (root / rel).write_text("")
    report = cc.check(root)
    assert not report.unresolved and rel in report.undeclared_inputs, (report.unresolved, report.undeclared_inputs)


def test_s6_a_symlinked_directory_is_followed_once_and_a_loop_ends(tmp_path):
    """Symlinks, D1's walk follows a symlinked directory (the choice), with a guard against a loop and no entry into a directory outside the
    repo. `tests/linked -> ../vendored` holds a conftest.py: the path through the link and the real one are both found. `a/loop -> ..` and a pair
    that point at each other end. A link to a directory outside the repo is not entered. Mutation: the walk not following links turns the first
    assertion red; no guard hangs the loop case; entering outside directories turns the last red."""
    root = _repo(tmp_path, {"vendored/conftest.py": ""})
    _link(root, "tests/linked", "../vendored")
    assert sorted(_undeclared(cc.check(root), "D1")) == ["tests/linked", "tests/linked/conftest.py", "vendored/conftest.py"]  # round 3: the link itself too
    loop = _repo(tmp_path / "loop", {"a/conftest.py": "", "b/x.txt": ""})
    _link(loop, "a/loop", "..")
    _link(loop, "a/to_b", "../b")
    _link(loop, "b/to_a", "../a")
    assert sorted(_undeclared(cc.check(loop), "D1")) == ["a/conftest.py", "b/to_a", "b/to_a/conftest.py"]
    out = _repo(tmp_path / "out" / "repo", {"sub/conftest.py": ""})
    (tmp_path / "out" / "elsewhere").mkdir()
    (tmp_path / "out" / "elsewhere" / "conftest.py").write_text("")
    _link(out, "ext", "../elsewhere")
    report = cc.check(out)
    assert list(_undeclared(report, "D1")) == ["sub/conftest.py"] and not report.unresolved, (report.undeclared_inputs, report.unresolved)


# =======================================================================================================================================
# Round 3 (review of the second round): the symlink class, closed. Every link on the way to a gate input is an input that must be owned, and the
# D1 walk is bounded.
# =======================================================================================================================================
# ---------------------------------------------------------------------------------------------------------------------------------------
# 1. Link chains: a -> b -> c.
# ---------------------------------------------------------------------------------------------------------------------------------------
_CHAIN = ("tests/_a.py", "src/_b.py", "vendor/_c.py")  # a (owned by /tests/) -> b (src/ is NOT owned) -> c (owned by /vendor/)


def _chain_repo(tmp_path: Path, rules=("/tools/", "/tests/", "/vendor/")) -> Path:
    """tests/_a.py -> ../src/_b.py -> ../vendor/_c.py, imported by a domain test. Each hop is resolved relative to its own link's directory."""
    root = _repo(tmp_path, {"tests/test_dom.py": "import _a\n", "vendor/_c.py": "V = 1\n"}, run_lines=_D4_RUN, codeowners_rules=rules)
    _link(root, "src/_b.py", "../vendor/_c.py")
    _link(root, "tests/_a.py", "../src/_b.py")
    return root


def test_c1_a_chain_reports_every_link_and_an_unowned_middle_link_is_red(tmp_path, monkeypatch, capsys):
    """Chains: with `a` and `c` declared and owned, `b` (the middle link) is still found and still undeclared, and the report names it. Retargeting
    `b` changes what runs and touches neither `a` nor `c`. Mutation: recording only the first link and the final target turns this red."""
    root = _chain_repo(tmp_path)
    a, b, c = _CHAIN
    assert sorted(_undeclared(cc.check(root), "D4")) == sorted(_CHAIN)
    _declare(monkeypatch, a, c)
    assert list(cc.check(root).undeclared_inputs) == [b], cc.check(root).undeclared_inputs
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert b in out and f"/{b} {OWNERS}" in out, out


def test_c1_every_intermediate_is_printed_with_the_route_that_reaches_it(tmp_path, capsys):
    """Chains: the intermediate is printed `(via a)` and the final target `(via ...)` with both links before it. Mutation: the route not
    recorded, or an intermediate printed without it, turns this red."""
    root = _chain_repo(tmp_path)
    a, b, c = _CHAIN
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert re.search(rf"^  {re.escape(b)} \(via {re.escape(a)}\)$", out, re.M), out
    via_c = re.search(rf"^  {re.escape(c)} \(via ([^)]*)\)$", out, re.M)
    assert via_c and a in via_c.group(1) and b in via_c.group(1), out


def test_c1_a_chain_is_green_once_all_three_are_owned_and_red_when_the_middle_is_not(tmp_path, monkeypatch):
    """Chains, the owned side: all three declared and owned is green; the middle one declared but unowned is red (uncovered). The DECLARED side
    too: only `a` declared, its middle link unowned, is red and the uncovered path is the middle link."""
    _declare(monkeypatch, *_CHAIN)
    assert _exit(_chain_repo(tmp_path / "owned", ("/tools/", "/tests/", "/vendor/", "/src/"))) == 0
    unowned_middle = _chain_repo(tmp_path / "unowned")
    assert [u[0] for u in cc.check(unowned_middle).uncovered] == ["src/_b.py"]
    assert _exit(unowned_middle) == 1
    only_a = _chain_repo(tmp_path / "only_a")
    monkeypatch.setattr(cc, "GATE_INPUTS", {"tests/_a.py": ("test-helper", "r")})
    assert [u[0] for u in cc.check(only_a).uncovered] == ["src/_b.py"], cc.check(only_a).uncovered  # a DECLARED link: each intermediate must be owned
    assert _exit(only_a) == 1


@pytest.mark.parametrize("form", ["loop", "second_hop_leaves_the_repo", "second_hop_dangles"])
def test_c1_a_chain_that_loops_leaves_the_repo_or_dangles_is_unresolved(tmp_path, form, capsys):
    """Chains: a loop `a -> b -> a`, a chain whose second hop leaves the repo, and one whose second hop dangles are UNRESOLVED (exit 1), as a
    single bad link is. Mutation: a walk with no hop limit hangs the loop; a hop that is not checked turns the others red."""
    root = _repo(tmp_path / "repo", {"tests/test_dom.py": "import _a\n"}, run_lines=_D4_RUN)
    outside = tmp_path / "outside.py"
    outside.write_text("")
    if form == "loop":
        _link(root, "tests/_a.py", "_b.py")
        _link(root, "tests/_b.py", "_a.py")
    else:
        _link(root, "tests/_a.py", "_b.py")
        _link(root, "tests/_b.py", str(outside) if form == "second_hop_leaves_the_repo" else "nowhere_at_all.py")
    report = cc.check(root)
    assert "tests/_a.py" in report.unresolved and not report.undeclared_inputs, (report.unresolved, report.undeclared_inputs)
    assert _exit(root) == 1
    assert "UNRESOLVED" in capsys.readouterr().out


def test_c1_control_a_single_link_is_unchanged(tmp_path):
    """Chains, control: one link is the link and its target, nothing else (the S1 shape)."""
    root = _s1(tmp_path)
    report = cc.check(root)
    assert sorted(report.undeclared_inputs) == ["src/engram/_real_helper.py", "tests/_link_helper.py"]
    assert report.symlinks == {"tests/_link_helper.py": "src/engram/_real_helper.py"}


# ---------------------------------------------------------------------------------------------------------------------------------------
# 2. Directory links on the path.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _dirlink_repo(tmp_path: Path, files: dict[str, str], rules=("/tools/", "/tests/", "/vendored/")) -> Path:
    """`tests/linked` is a symlink to the directory `vendored/`, which holds `files` (paths relative to the repo root)."""
    root = _repo(tmp_path, files, codeowners_rules=rules)
    _link(root, "tests/linked", "../vendored")
    return root


def test_c2_a_conftest_under_a_directory_link_needs_the_link_declared_and_owned(tmp_path, monkeypatch, capsys):
    """Directory links: `tests/linked/conftest.py` is reached through the directory link `tests/linked`. Declaring the conftest's link path and its
    real file used to be enough; retargeting the directory link changes every file under it, so the link path itself is an input. Red until it
    is declared, green once declared and owned. Mutation: a route that records only file links turns the first assertion red."""
    root = _dirlink_repo(tmp_path, {"vendored/conftest.py": ""})
    _declare(monkeypatch, "tests/linked/conftest.py", "vendored/conftest.py", cls="test-run-config")
    assert list(cc.check(root).undeclared_inputs) == ["tests/linked"], cc.check(root).undeclared_inputs
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert "tests/linked" in out and f"/tests/linked {OWNERS}" in out, out
    _declare(monkeypatch, "tests/linked", "tests/linked/conftest.py", "vendored/conftest.py", cls="test-run-config")
    report = cc.check(root)
    assert not report.undeclared_inputs and not report.uncovered and not report.unresolved, (report.undeclared_inputs, report.uncovered, report.unresolved)
    assert _exit(root) == 0


def test_c2_a_declared_directory_link_is_valid_and_must_be_owned(tmp_path, monkeypatch):
    """Directory links, declared side: a declared directory link is a valid declaration (not stale, not unresolved) and is checked for an owner;
    a declared FILE reached through a directory link needs the link owned too. Mutation: a declared directory link reported unresolved turns the
    first assertion red; the link on a declared file's path not checked turns the second red."""
    unowned = _dirlink_repo(tmp_path / "unowned", {"vendored/conftest.py": ""}, rules=("/tools/", "/vendored/"))
    _declare(monkeypatch, "tests/linked")
    report = cc.check(unowned)
    assert not report.stale_inputs and not report.unresolved, (report.stale_inputs, report.unresolved)
    assert [u[0] for u in report.uncovered] == ["tests/linked"], report.uncovered
    assert _exit(unowned) == 1
    _declare(monkeypatch, "tests/linked/conftest.py", "vendored/conftest.py")
    assert "tests/linked" in [u[0] for u in cc.check(unowned).uncovered]
    owned = _dirlink_repo(tmp_path / "owned", {"vendored/conftest.py": ""})
    _declare(monkeypatch, "tests/linked", "tests/linked/conftest.py", "vendored/conftest.py")
    report = cc.check(owned)
    assert not report.uncovered and not report.unresolved, (report.uncovered, report.unresolved)
    assert _exit(owned) == 0


def test_c2_the_pattern_that_owns_a_directory_link_is_the_one_without_a_trailing_slash(tmp_path, monkeypatch, capsys):
    """Directory links, the CODEOWNERS form. The changed path in a diff for a retargeted directory link is the link entry `lnk` itself, with no
    trailing slash. The resolver matches a trailing-slash pattern to directories only, so `/lnk/` owns `lnk/conftest.py` and NOT `lnk`; `/lnk`
    owns both. So the line the report suggests, `/lnk <owners>`, is the one that works. Mutation: a suggested line with a trailing slash stays
    red after it is added."""
    assert cc.owning_rule("lnk", [("/lnk/", ["@o"])]) is None
    assert cc.owning_rule("lnk/conftest.py", [("/lnk/", ["@o"])]) is not None
    assert cc.owning_rule("lnk", [("/lnk", ["@o"])]) is not None
    root = _repo(tmp_path, {"real/conftest.py": ""}, codeowners_rules=("/tools/", "/real/", "/lnk/"))
    _link(root, "lnk", "real")
    _declare(monkeypatch, "lnk/conftest.py", "real/conftest.py", "lnk", cls="test-run-config")
    assert [u[0] for u in cc.check(root).uncovered] == ["lnk"]  # `/lnk/` does not own the link entry
    assert _exit(root) == 1
    suggestion = cc.check(root).uncovered[0][3]
    assert suggestion == f"/lnk {OWNERS}", suggestion
    with open(root / ".github" / "CODEOWNERS", "a") as fh:
        fh.write(suggestion + "\n")
    assert _exit(root) == 0, capsys.readouterr().out


def test_c2_a_helper_reached_through_a_directory_link_needs_the_link_too(tmp_path, monkeypatch, capsys):
    """Directory links, D4: a domain test imports `lk.helper`, which is `tests/lk/helper.py` where `tests/lk` links to `vendored/`. The helper's
    link path, its real file and the directory link are all undeclared; declaring all but the directory link stays red. Mutation: a route that
    records only file links turns the second assertion red."""
    root = _repo(
        tmp_path,
        {"tests/test_dom.py": "from lk import helper\n", "vendored/helper.py": "V = 1\n"},
        run_lines=_D4_RUN,
        codeowners_rules=("/tools/", "/tests/", "/vendored/"),
    )
    _link(root, "tests/lk", "../vendored")
    assert sorted(_undeclared(cc.check(root), "D4")) == ["tests/lk", "tests/lk/helper.py", "vendored/helper.py"], cc.check(root).undeclared_inputs
    _declare(monkeypatch, "tests/lk/helper.py", "vendored/helper.py")
    assert list(cc.check(root).undeclared_inputs) == ["tests/lk"]
    assert _exit(root) == 1
    assert f"/tests/lk {OWNERS}" in capsys.readouterr().out
    _declare(monkeypatch, "tests/lk", "tests/lk/helper.py", "vendored/helper.py")
    assert _exit(root) == 0


def test_c2_control_a_conftest_under_a_real_directory_is_unchanged(tmp_path, monkeypatch):
    """Directory links, control: the same conftest in a real directory needs no extra declaration."""
    root = _repo(tmp_path, {"vendored/conftest.py": ""}, codeowners_rules=("/tools/", "/vendored/"))
    assert list(cc.check(root).undeclared_inputs) == ["vendored/conftest.py"]
    _declare(monkeypatch, "vendored/conftest.py", cls="test-run-config")
    assert _exit(root) == 0


# ---------------------------------------------------------------------------------------------------------------------------------------
# 3. A bounded walk.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _count_scandir(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = os.scandir

    def counting(path="."):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(cc.os, "scandir", counting)
    return calls


def _fanout_repo(tmp_path: Path, n: int) -> Path:
    """The reviewer's plant: n directories, each holding a conftest.py and a link to every other one."""
    root = _repo(tmp_path, {f"d{i}/conftest.py": "" for i in range(n)}, codeowners_rules=("/tools/",))
    for i in range(n):
        for j in range(n):
            if i != j:
                _link(root, f"d{i}/to_d{j}", f"../d{j}")
    return root


def test_c3_a_fan_out_of_links_is_walked_in_bounded_time_and_the_cap_is_reported(tmp_path, monkeypatch, capsys):
    """Bounded walk: 7 directories that each link to all the others took 5.1 s (factorial). Each REAL directory is scanned once, and the aliases of
    a real directory are capped, so the work is bounded. Asserted two ways: the number of directory scans (robust) and the time (generous
    slack). Past the cap the directory is reported UNRESOLVED with its reason, never dropped. Mutation: a walk per link path turns the scan count
    red; a dropped cap report turns the last two red."""
    root = _fanout_repo(tmp_path, 7)
    calls = _count_scandir(monkeypatch)
    t0 = time.monotonic()
    report = cc.check(root)
    elapsed = time.monotonic() - t0
    scans_of_the_tree = [c for c in calls if str(root) in c and ".github" not in c]
    assert len(scans_of_the_tree) <= 9, len(scans_of_the_tree)  # the root, tools/ and the 7 directories, each once
    assert elapsed < 1.0, elapsed
    assert any(places == [("too many link aliases", 0)] for places in report.unresolved.values()), report.unresolved
    assert _exit(root) == 1
    assert "too many link aliases" in capsys.readouterr().out


def test_c3_a_conftest_under_a_link_alias_of_an_already_walked_directory_is_found_under_its_link_path(tmp_path):
    """Bounded walk: a real directory linked from two places is found under every path (the real one and each link path), with the link paths
    reported. Mutation: an alias skipped because its target was already walked turns this red."""
    root = _repo(tmp_path, {"vendored/conftest.py": "", "vendored/deep/conftest.py": ""}, codeowners_rules=("/tools/",))
    _link(root, "tests/l1", "../vendored")
    _link(root, "docs/l2", "../vendored")
    found = sorted(_undeclared(cc.check(root), "D1"))
    assert found == sorted(
        [
            "vendored/conftest.py",
            "vendored/deep/conftest.py",
            "tests/l1",
            "tests/l1/conftest.py",
            "tests/l1/deep/conftest.py",
            "docs/l2",
            "docs/l2/conftest.py",
            "docs/l2/deep/conftest.py",
        ]
    ), found


def test_c3_each_real_directory_is_scanned_once_whatever_links_reach_it(tmp_path, monkeypatch):
    """Bounded walk, the scan count with a small plant: `vendored` is reached through three links and scanned once. Mutation: a scan per link
    path turns this red."""
    root = _repo(tmp_path, {"vendored/conftest.py": ""}, codeowners_rules=("/tools/",))
    for i in range(3):
        _link(root, f"l{i}", "vendored")
    calls = _count_scandir(monkeypatch)
    cc.check(root)
    assert sum(1 for c in calls if os.path.realpath(c) == os.path.realpath(root / "vendored")) == 1, calls  # a scan through a link path counts


def test_c3_exceeding_the_alias_cap_is_reported_not_dropped_and_staying_at_it_is_not(tmp_path, monkeypatch, capsys):
    """Bounded walk: the cap on paths that reach one real directory. One over the cap reports the directory UNRESOLVED with the reason (exit 1);
    at the cap nothing is reported (control). Mutation: the over-cap paths silently dropped turns the first assertion red; a cap that counts one
    too few turns the control red."""
    root = _repo(tmp_path, {"vendored/conftest.py": ""}, codeowners_rules=("/tools/",))
    for i in range(3):
        _link(root, f"l{i}", "vendored")
    monkeypatch.setattr(cc, "_MAX_LINK_ALIASES", 3, raising=False)  # the real path plus 3 links = 4 paths reach vendored: one over
    report = cc.check(root)
    assert report.unresolved.get("vendored") == [("too many link aliases", 0)], report.unresolved
    assert _exit(root) == 1
    assert "too many link aliases" in capsys.readouterr().out
    monkeypatch.setattr(cc, "_MAX_LINK_ALIASES", 4, raising=False)
    assert not cc.check(root).unresolved
