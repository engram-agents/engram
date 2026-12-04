"""#5010: the follow-ups from #5009 (the gate-input phase of #5000 / #5007).

Four items. Each cell below says whether it is NEW behaviour (red on the tool before the fix) or a PIN of behaviour that was already right (green
before; its job is to turn a mutant red).

R1  Route rule for #5000 references (NEW). A file a workflow runs by name, reached through a symlink chain or a symlinked directory, needs EVERY
    link on its route owned, as a gate input does (#5007 D1 to D4): chain intermediates and directory links, not only the first link and the
    final target. A reference's route links need owning, not declaring. Each unowned link is reported with `(via ...)` and the suggested line;
    for a directory link the line is `/link` with no trailing slash. A tree with no such route is unchanged.
R2  The real alias cap (PIN). `_MAX_LINK_ALIASES` is 64: 64 paths reaching one real directory are accepted and the 65th is reported. The cell
    uses the real constant, never a patched one.
R3  D3's domain-script skip, both sides (PIN). The skip in `_drift` is `script in symlinks or _is_test_module(script) or
    script.startswith(_TEST_DIRS)`. Two conditions are pinned here: a non-test helper module UNDER `tests/` or `src/forum/tests/` (a path under
    `_TEST_DIRS`, not test_*.py, not conftest.py) that makes a load-by-path call is skipped; the same load in a non-test script OUTSIDE those
    directories is scanned. The two cells differ only in the script's directory. (The `_is_test_module` condition is pinned by the 5007 file.)
R4  GATE_INPUTS class strings (NEW). A class outside {loaded-by-path, test-run-config, dependency-spec, test-helper, baseline} is reported on a
    plain-words line naming the entry and its class, and the check exits 1. A valid class stays green (PIN).

Synthetic repositories live under tmp_path (no git). An autouse fixture blanks the declared maps, so a synthetic repo is not red because the real
declarations read as stale in it; the one real-tree cell puts them back.
"""

from __future__ import annotations

import importlib.util
import os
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
    "GATE_INPUT_D1_EXEMPTIONS": dict(getattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {})),
    "EXCLUSIONS": dict(cc.EXCLUSIONS),
}
KNOWN_CLASSES = ("loaded-by-path", "test-run-config", "dependency-spec", "test-helper", "baseline")


@pytest.fixture(autouse=True)
def _blank_declarations(monkeypatch):
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_D1_EXEMPTIONS", {}, raising=False)


# ---------------------------------------------------------------------------------------------------------------------------------------
# Synthetic repositories (the shape the 5007 file uses).
# ---------------------------------------------------------------------------------------------------------------------------------------
_RUN_PATH = re.compile(r"(?<![\w./$-])((?:tools|src|tests)/[\w./-]*\.py)\b")


def _workflow(*run_lines: str) -> str:
    body = "\n".join(f"          {ln}" for ln in run_lines)
    return "name: w\non: pull_request\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - name: s\n        run: |\n" + body + "\n"


def _repo(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    run_lines: tuple[str, ...] = ("python3 tools/gate.py",),
    codeowners_rules: tuple[str, ...] = ("/tools/", "/tests/", "/src/"),
) -> Path:
    """One workflow with `run_lines`, CODEOWNERS owning `/.github/` and `codeowners_rules`, `files` written, and every .py the run lines name
    present (empty when `files` does not give it)."""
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


def _link(root: Path, rel: str, target: str) -> None:
    """A symlink at `rel` whose text is `target` (relative to the link's directory)."""
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, root / rel)


def _undeclared(report, rule: str | None = None) -> dict[str, list[tuple[str, str]]]:
    if rule is None:
        return dict(report.undeclared_inputs)
    return {p: [x for x in places if x[0] == rule] for p, places in report.undeclared_inputs.items() if any(x[0] == rule for x in places)}


def _uncovered_paths(report) -> list[str]:
    return [u[0] for u in report.uncovered]


# ---------------------------------------------------------------------------------------------------------------------------------------
# R1. The route rule for #5000 references.
# ---------------------------------------------------------------------------------------------------------------------------------------
_A, _B, _C = "tools/zz_a.py", "tools/zz_b.py", "src/engram/tools/zz_c.py"
_REF_RUN = ("python3 tools/zz_a.py",)


def _chain_ref_repo(tmp_path: Path, rules: tuple[str, ...]) -> Path:
    """The workflow runs `tools/zz_a.py`, a link to `zz_b.py`, a link to `../src/engram/tools/zz_c.py`. `rules` are the whole CODEOWNERS rule set
    after `/.github/`: a directory rule such as `/tools/` would own the middle link too, so each test names the files."""
    root = _repo(tmp_path, {_C: "C = 1\n"}, run_lines=_REF_RUN, codeowners_rules=rules)
    (root / _A).unlink()  # _repo wrote an empty file where the first link goes
    _link(root, _B, "../src/engram/tools/zz_c.py")
    _link(root, _A, "zz_b.py")
    return root


def test_r1_an_unowned_middle_link_of_a_chain_a_reference_runs_through_is_red(tmp_path, capsys):
    """NEW. First link and final target owned, the middle link not: retargeting the middle link changes what runs and touches neither. The report
    names it with the line to add and with the link it is reached `(via ...)`. Mutation: the route rule off for references, or the intermediate
    dropped from the route, turns this red."""
    root = _chain_ref_repo(tmp_path, (f"/{_A}", f"/{_C}"))
    report = cc.check(root)
    assert _uncovered_paths(report) == [_B], report.uncovered
    assert report.uncovered[0][1:] == ("w.yml", 9, f"/{_B} {OWNERS}"), report.uncovered
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert re.search(rf"^  w\.yml:9  {re.escape(_B)} \(via {re.escape(_A)}\)$", out, re.M), out
    assert f"/{_B} {OWNERS}" in out, out


def test_r1_a_chain_is_green_once_every_link_is_owned_and_needs_no_declaration(tmp_path):
    """PIN (green before, green after). All three owned: green, with nothing declared: a reference's route links are owned, not declared."""
    root = _chain_ref_repo(tmp_path, (f"/{_A}", f"/{_B}", f"/{_C}"))
    report = cc.check(root)
    assert not report.uncovered and not report.unresolved and not report.undeclared_inputs, (report.uncovered, report.unresolved)
    assert report.symlinks.get(_A) == _C
    assert _exit(root) == 0


def test_r1_adding_the_suggested_line_for_the_middle_link_makes_it_green(tmp_path, capsys):
    """NEW. The printed remedy works: appending the suggested line turns the check green. Mutation: a suggested line for the wrong path stays red."""
    root = _chain_ref_repo(tmp_path, (f"/{_A}", f"/{_C}"))
    uncovered = cc.check(root).uncovered
    assert _uncovered_paths(cc.check(root)) == [_B], uncovered
    with open(root / ".github" / "CODEOWNERS", "a") as fh:
        fh.write(uncovered[0][3] + "\n")
    assert _exit(root) == 0, capsys.readouterr().out


def _dirlink_ref_repo(tmp_path: Path, rules: tuple[str, ...]) -> Path:
    """The workflow runs `lnk/x.py`; `lnk` is a link, at the repo root, to the directory `src/real`."""
    root = _repo(tmp_path, {"src/real/x.py": "X = 1\n"}, run_lines=("python3 lnk/x.py",), codeowners_rules=rules)
    _link(root, "lnk", "src/real")
    return root


def test_r1_a_directory_link_on_a_references_route_must_be_owned_with_no_trailing_slash_line(tmp_path, capsys):
    """NEW. `/lnk/` owns `lnk/x.py` but not the link entry `lnk` (a trailing-slash pattern matches directories only). Retargeting the link
    changes what runs, so it is reported with the line `/lnk <owners>` (no trailing slash, as #5009 pinned), and adding that line makes it
    green. Mutation: a route that keeps file links only, or the rule off for references, turns this red."""
    root = _dirlink_ref_repo(tmp_path, ("/lnk/", "/src/"))
    report = cc.check(root)
    assert _uncovered_paths(report) == ["lnk"], report.uncovered
    suggestion = report.uncovered[0][3]
    assert suggestion == f"/lnk {OWNERS}", suggestion
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert re.search(r"^  w\.yml:9  lnk \(via lnk/x\.py\)$", out, re.M), out
    assert suggestion in out, out
    with open(root / ".github" / "CODEOWNERS", "a") as fh:
        fh.write(suggestion + "\n")
    assert _exit(root) == 0, capsys.readouterr().out


def test_r1_a_directory_link_that_is_owned_is_green(tmp_path):
    """PIN. The link owned (`/lnk`) and the target owned: green."""
    root = _dirlink_ref_repo(tmp_path, ("/lnk", "/src/"))
    report = cc.check(root)
    assert not report.uncovered and not report.unresolved, (report.uncovered, report.unresolved)
    assert _exit(root) == 0


def test_r1_control_an_ordinary_reference_and_a_single_owned_link_are_unchanged(tmp_path):
    """PIN. A file with no link on its route reports nothing extra, and one link whose two ends are owned is the link and its target only."""
    plain = _repo(tmp_path / "plain")
    assert not cc.check(plain).uncovered and not cc.check(plain).routes
    root = _repo(tmp_path / "one", {"src/engram/tools/zz_c.py": ""}, run_lines=_REF_RUN, codeowners_rules=(f"/{_A}", f"/{_C}"))
    (root / _A).unlink()
    _link(root, _A, "../src/engram/tools/zz_c.py")
    report = cc.check(root)
    assert not report.uncovered and report.symlinks == {_A: _C}, (report.uncovered, report.symlinks)


def test_r1_a_chain_that_leaves_the_repo_is_unresolved_not_dropped(tmp_path):
    """PIN. The route rule does not swallow a bad route: a reference whose link leaves the repo stays UNRESOLVED (exit 1)."""
    root = _repo(tmp_path / "repo", run_lines=_REF_RUN, codeowners_rules=(f"/{_A}",))
    outside = tmp_path / "outside.py"
    outside.write_text("")
    (root / _A).unlink()
    _link(root, _A, str(outside))
    assert _A in cc.check(root).unresolved
    assert _exit(root) == 1


def test_r1_the_real_tree_has_no_such_route_and_stays_green(monkeypatch):
    """PIN. The real tree, with the real declarations: no reference takes an unowned route, so nothing is uncovered or unresolved."""
    for name, value in _REAL.items():
        monkeypatch.setattr(cc, name, dict(value))
    report = cc.check(ROOT)
    assert not report.uncovered and not report.unresolved and not report.undeclared_inputs, (report.uncovered, report.unresolved)
    assert _exit(ROOT) == 0


# ---------------------------------------------------------------------------------------------------------------------------------------
# R2. The real alias cap.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _alias_repo(tmp_path: Path, links: int) -> Path:
    """`vendored/` holds a conftest.py; `links` links reach it, so `links + 1` paths reach the one real directory."""
    root = _repo(tmp_path, {"vendored/conftest.py": ""}, codeowners_rules=("/tools/",))
    for i in range(links):
        _link(root, f"l{i:03d}", "vendored")
    return root


def test_r2_the_real_cap_accepts_64_paths_to_one_directory_and_reports_the_65th(tmp_path, capsys):
    """PIN, at the real value (no patching). 64 paths (the real directory and 63 links) are accepted and every one is listed; the 65th path is
    reported UNRESOLVED with its reason (exit 1). Mutation: a cap of 640 accepts the 65th (second half red); a cap of 63 reports at 64 (first
    half red)."""
    at_cap = _alias_repo(tmp_path / "at", 63)
    report = cc.check(at_cap)
    assert not report.unresolved, report.unresolved
    found = _undeclared(report, "D1")
    assert "l062/conftest.py" in found and "vendored/conftest.py" in found, sorted(found)
    assert sum(1 for p in found if p.endswith("conftest.py")) == 64, len(found)
    over = _alias_repo(tmp_path / "over", 64)
    report = cc.check(over)
    assert report.unresolved.get("vendored") == [("too many link aliases", 0)], report.unresolved
    assert _exit(over) == 1
    assert "too many link aliases" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------------------------------------------------
# R3. D3's domain-script skip, both sides.
# ---------------------------------------------------------------------------------------------------------------------------------------
_LOAD = (
    "import importlib.util\n"
    "from pathlib import Path\n"
    "here = Path(__file__).resolve().parent\n"
    'spec = importlib.util.spec_from_file_location("m", here / "loaded_x.py")\n'
)


@pytest.mark.parametrize("test_dir", ["tests", "src/forum/tests"])
def test_r3_a_non_test_helper_under_a_test_directory_that_loads_by_path_is_skipped(tmp_path, test_dir):
    """PIN, the skip's `script.startswith(_TEST_DIRS)` condition. The workflow runs a helper (not test_*.py, not conftest.py) under tests/ or
    src/forum/tests/; it makes a load-by-path call and names a sibling, which is NOT a D3 finding. Mutation: the skip removed turns this red."""
    helper = f"{test_dir}/_helper.py"
    root = _repo(tmp_path, {helper: _LOAD, f"{test_dir}/loaded_x.py": ""}, run_lines=(f"python3 {helper}",))
    report = cc.check(root)
    assert not report.undeclared_inputs, _undeclared(report)
    assert _exit(root) == 0


@pytest.mark.parametrize("script_dir", ["tools", "src/engram", "src/forum", "src/build"])
def test_r3_the_same_load_in_a_non_test_script_outside_the_test_directories_is_scanned(tmp_path, script_dir):
    """PIN, the other side of the same skip. The identical load in a script the workflow runs from outside tests/ and src/forum/tests/ IS scanned:
    the sibling it names is an undeclared D3 input. Mutation: the skip widened to every non-test file turns this red."""
    script = f"{script_dir}/gate.py"
    root = _repo(tmp_path, {script: _LOAD, f"{script_dir}/loaded_x.py": ""}, run_lines=(f"python3 {script}",), codeowners_rules=("/tools/", "/tests/", "/src/"))
    found = _undeclared(cc.check(root), "D3")
    assert list(found) == [f"{script_dir}/loaded_x.py"], _undeclared(cc.check(root))
    assert [w.split(":")[0] for _r, w in found[f"{script_dir}/loaded_x.py"]] == [script], found
    assert _exit(root) == 1


# ---------------------------------------------------------------------------------------------------------------------------------------
# R4. GATE_INPUTS class strings.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_r4_a_class_outside_the_known_set_is_reported_naming_the_entry_and_the_class(tmp_path, monkeypatch, capsys):
    """NEW. `test-helpr` (a typo) on a declared, existing, owned entry: exit 1, and a line that names the entry and its bad class. Mutation: the
    check off turns the exit red; a message that omits the entry or the class turns the line assertions red."""
    root = _repo(tmp_path)
    monkeypatch.setattr(cc, "GATE_INPUTS", {"tools/gate.py": ("test-helpr", "a reason")})
    assert _exit(root) == 1
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if "test-helpr" in ln]
    assert len(lines) == 1, out
    assert "tools/gate.py" in lines[0], lines[0]
    assert "class" in lines[0].lower(), lines[0]


def test_r4_the_known_classes_are_the_five_and_each_is_accepted(tmp_path, monkeypatch):
    """PIN. Each of the five valid classes on the same entry is green; the tool's own list is the five. Mutation: a valid class rejected (a check
    that is too strict) turns this red."""
    root = _repo(tmp_path)
    for cls in KNOWN_CLASSES:
        monkeypatch.setattr(cc, "GATE_INPUTS", {"tools/gate.py": (cls, "a reason")})
        assert not cc.check(root).uncovered and _exit(root) == 0, cls
    assert set(_REAL["GATE_INPUTS"][p][0] for p in _REAL["GATE_INPUTS"]) <= set(KNOWN_CLASSES)


@pytest.mark.parametrize("bad", ["", "Test-Helper", "test_helper", "loaded-by-path ", "other"])
def test_r4_every_unknown_spelling_is_reported(tmp_path, monkeypatch, bad, capsys):
    """NEW. Case, underscore, trailing space, the empty string and a plain unknown word are all outside the set. Mutation: a case-insensitive or
    prefix comparison turns some of these red."""
    root = _repo(tmp_path)
    monkeypatch.setattr(cc, "GATE_INPUTS", {"tools/gate.py": (bad, "a reason")})
    assert _exit(root) == 1, repr(bad)
    assert "tools/gate.py" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------------------------------------------------
# Round 2 of the review of the route rule (R1): behaviours of the route-link loop no cell pinned.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _append_rules(root: Path, *lines: str) -> None:
    with open(root / ".github" / "CODEOWNERS", "a") as fh:
        fh.write("".join(f"{ln}\n" for ln in lines))


def test_r1_an_ownerless_codeowners_line_does_not_own_the_middle_link_of_a_chain(tmp_path, capsys):
    """PIN (green before, green after). A CODEOWNERS line with no owners never owns a route link, exactly as for a referenced file. The middle link
    is matched by a line that names no owner: it is UNCOVERED, not owned. Mutation: `if rule is None` in the route-link loop (the owner check
    dropped) turns this red."""
    root = _chain_ref_repo(tmp_path, (f"/{_A}", f"/{_C}"))
    _append_rules(root, f"/{_B}")
    report = cc.check(root)
    assert _uncovered_paths(report) == [_B], report.uncovered
    assert _exit(root) == 1
    assert re.search(rf"^  w\.yml:9  {re.escape(_B)} \(via {re.escape(_A)}\)$", capsys.readouterr().out, re.M)


def test_r1_an_ownerless_codeowners_line_does_not_own_a_directory_link_on_a_route(tmp_path, capsys):
    """PIN. The same for a directory link: `/lnk` with no owners matches the link entry `lnk`, and a later `/lnk/ <owners>` owns only what is under
    it (`lnk/x.py`), so the link is UNCOVERED. Mutation: `if rule is None` in the route-link loop turns this red."""
    root = _dirlink_ref_repo(tmp_path, ("/src/",))
    _append_rules(root, "/lnk", f"/lnk/ {OWNERS}")
    report = cc.check(root)
    assert _uncovered_paths(report) == ["lnk"], report.uncovered
    assert _exit(root) == 1
    assert re.search(r"^  w\.yml:9  lnk \(via lnk/x\.py\)$", capsys.readouterr().out, re.M)


def test_r1_a_route_that_goes_out_of_the_repo_and_back_in_is_unresolved_never_clean(tmp_path, capsys):
    """PIN (green before, green after). `_route` cannot return None for a path in `files` on most inputs: `_Collector._add_file` has already put
    loops, dangling links and links that end outside the repo in UNRESOLVED. It CAN for one input: a link whose text goes up past the repo root
    and comes back (`../../repo/tools/zz_real.py`). `_add_file` resolves it to a file inside the repo and accepts it; `_route` follows `..` one
    component at a time and gives up at the root. The reference must then be UNRESOLVED (exit 1), never silently clean. Mutation: the two lines
    that add the reference's places to `report.unresolved` in the `route is None` branch removed turns this red."""
    root = _repo(tmp_path / "repo", {"tools/zz_real.py": "X = 1\n"}, run_lines=_REF_RUN, codeowners_rules=("/tools/",))
    (root / _A).unlink()
    _link(root, _A, "../../repo/tools/zz_real.py")
    assert cc._route(root, _A) is None  # the precondition: _route gives up on this route
    assert (root / _A).is_file()  # and the kernel follows it
    report = cc.check(root)
    assert _A in report.unresolved, (report.unresolved, report.uncovered)
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out and _A in out.split("UNRESOLVED", 1)[1], out


def _shared_link_repo(tmp_path: Path, run_lines: tuple[str, ...]) -> Path:
    """Two references, `tools/zz_a.py` and `tools/zz_d.py`, each a link to the one middle link `tools/zz_m.py`, a link to the real file
    `src/engram/tools/zz_c.py`. The references and the real file are owned; the shared middle link is not."""
    root = _repo(tmp_path, {_C: "C = 1\n"}, run_lines=run_lines, codeowners_rules=(f"/{_A}", "/tools/zz_d.py", f"/{_C}"))
    for ref in (_A, "tools/zz_d.py"):
        (root / ref).unlink()
    _link(root, "tools/zz_m.py", "../src/engram/tools/zz_c.py")
    _link(root, _A, "zz_m.py")
    _link(root, "tools/zz_d.py", "zz_m.py")
    return root


def test_r1_one_unowned_link_shared_by_two_references_is_listed_for_every_place(tmp_path, capsys):
    """NEW. The #5000 rule for an unowned referenced file lists one row per place it is named. The same holds for a route link: two workflow
    steps (lines 9 and 10) run two files whose routes share the unowned `tools/zz_m.py`, so the link has one row for each place, once each.
    The printer writes the suggested line under every row (as it does for a referenced file named twice), so the line appears twice.
    Mutation: the old skip (`any(u[0] == link for u in report.uncovered)`) lists the link for the first reference's place only."""
    root = _shared_link_repo(tmp_path, ("python3 tools/zz_a.py", "python3 tools/zz_d.py"))
    report = cc.check(root)
    rows = [(u[0], u[1], u[2]) for u in report.uncovered]
    assert sorted(rows) == [("tools/zz_m.py", "w.yml", 9), ("tools/zz_m.py", "w.yml", 10)], report.uncovered
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert len(re.findall(r"^  w\.yml:(?:9|10)  tools/zz_m\.py \(via ", out, re.M)) == 2, out
    assert out.count(f"/tools/zz_m.py {OWNERS}") == 2, out


def test_r1_a_shared_link_reached_from_one_place_twice_is_listed_once(tmp_path):
    """PIN (no-duplicate rows; green before, green after). One workflow line runs both references, so the shared link is reached twice from the same place (w.yml:9). It is
    one row, not two. Mutation: the dedupe on (link, workflow, line) dropped turns this red."""
    root = _shared_link_repo(tmp_path, ("python3 tools/zz_a.py && python3 tools/zz_d.py",))
    rows = [(u[0], u[1], u[2]) for u in cc.check(root).uncovered]
    assert rows == [("tools/zz_m.py", "w.yml", 9)], rows


def test_r1_a_link_that_is_itself_a_reference_is_not_listed_twice(tmp_path):
    """PIN. A link that is itself a reference is checked by the first loop and skipped by the route-link loop: a chain whose first link is a
    reference and unowned appears once for that place. Two guards hold this (the `link in files` skip and the (link, workflow, line) dedupe), so
    dropping one alone stays green; dropping both turns this red."""
    root = _chain_ref_repo(tmp_path, (f"/{_B}", f"/{_C}"))  # the first link `tools/zz_a.py` is the reference, and unowned
    rows = [(u[0], u[1], u[2]) for u in cc.check(root).uncovered]
    assert rows == [(_A, "w.yml", 9)], rows


def test_r1_an_unresolvable_reference_named_in_two_places_is_unresolved_once_per_place(tmp_path, capsys):
    """PIN (green before, green after). The out-and-back link of the cell above, run by two workflow steps (lines 9 and 10). The reference is
    UNRESOLVED for both places, not for the first only (exit 1). Mutation: the `route is None` branch adding `files[path][0]` instead of
    every place turns this red."""
    root = _repo(tmp_path / "repo", {"tools/zz_real.py": "X = 1\n"}, run_lines=("python3 tools/zz_a.py", "python3 tools/zz_a.py"), codeowners_rules=("/tools/",))
    (root / _A).unlink()
    _link(root, _A, "../../repo/tools/zz_real.py")
    assert cc._route(root, _A) is None  # the precondition: _route gives up on this route
    report = cc.check(root)
    assert sorted(report.unresolved.get(_A, [])) == [("w.yml", 9), ("w.yml", 10)], report.unresolved
    assert _exit(root) == 1
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out and re.search(rf"{re.escape(_A)}  \(.*w\.yml:9.*w\.yml:10.*\)", out.split("UNRESOLVED", 1)[1]), out


def test_r1_a_directory_link_reached_by_two_references_names_both_on_every_row(tmp_path, capsys):
    """PIN (green before, green after). `lnk` is an unowned directory link; two steps run `lnk/x.py` and `lnk/y.py`. The link has one row per
    place (lines 9 and 10), and each row carries `(via lnk/x.py, lnk/y.py)`: the printer's fallback lists every reference whose route starts at
    the link, whichever row it is. Mutation: the fallback naming only the first reference (`reached[:1]`) turns this red."""
    root = _repo(
        tmp_path,
        {"src/real/x.py": "X = 1\n", "src/real/y.py": "Y = 1\n"},
        run_lines=("python3 lnk/x.py", "python3 lnk/y.py"),
        codeowners_rules=("/lnk/", "/src/"),
    )
    _link(root, "lnk", "src/real")
    report = cc.check(root)
    assert sorted((u[0], u[2]) for u in report.uncovered) == [("lnk", 9), ("lnk", 10)], report.uncovered
    assert _exit(root) == 1
    out = capsys.readouterr().out
    for line in (9, 10):
        assert re.search(rf"^  w\.yml:{line}  lnk \(via lnk/x\.py, lnk/y\.py\)$", out, re.M), out
