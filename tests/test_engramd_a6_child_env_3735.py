"""Contract tests for the A6 session-start arm's child environment (#3735, part of #2652).

Written BEFORE the change (contract-first). The finding: `--hook session-start` fires the measured hook as a fresh
child with `env=rig.env`, a FIXED list of variables that left out LD_LIBRARY_PATH, while the owner inherits the
driver's environment. With LD_LIBRARY_PATH pointing at a newer SQLite, the driver and the owner loaded it, the hook
child loaded the system one, and the result's `env.sqlite` (read in the DRIVER) named a build the measured code
never ran on.

The contract:
  C1  `SessionStartRig.env` carries LD_LIBRARY_PATH (same value) when the driver's environment has it; the key is
      absent (not empty) otherwise. No other variable is added.
  C2  before the first fire, two probe children run with `sys.executable` (one with the hook's env, one with the
      owner's env) and report python and sqlite versions; the result's `env` block carries them as `hook_child`
      and `owner_child` beside the driver's values.
  C3  driver / hook child / owner child disagreeing on SQLite -> the run raises WrongBuild BEFORE any fire; the
      message names the three versions; main() exits EXIT_WRONG_BUILD (6) with one stderr line naming them.
  C4  the same for Python versions.
  C5  with --emit-runs, a wrong-build run appends ONE attempts-ledger line: emitted false, reason
      `wrong_build: <the three versions>`.
  C6  every spawn site starts its child with the environment the check probed: the hook sites (the fire,
      run_driver, the cold row's hook) with `rig.env`, the owner sites (launch_owner, the cold row's owner) with
      `owner_env(home)`.

Every test docstring names the mutation it must turn red under.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "engramd_a6_latency.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("engramd_a6_latency_childenv_3735", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_TOOL = _load_tool()


@pytest.fixture(scope="module")
def tool():
    return _TOOL


@pytest.fixture(autouse=True)
def _no_outer_bytecode_flag(monkeypatch):
    """Keep the run's own PYTHONDONTWRITEBYTECODE out of the owner env: `_is_hook_env` reads that variable to
    tell the hook child from the owner child."""
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)


def _rig(tool, tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return tool.SessionStartRig(tmp_path / "hook.py", home, tmp_path / "scratch", tmp_path / "plugin", installed=False)


def _is_hook_env(env):
    return "PYTHONDONTWRITEBYTECODE" in env   # set by the rig's fixed env; absent from the owner's (see the fixture)


def _fake_probe(tool, driver_python=None, driver_sqlite=None, **hook_over):
    """A probe that answers the driver's own versions for the owner child and `hook_over` changes for the hook child."""
    py = driver_python or sys.version.split()[0]
    sq = driver_sqlite or tool.sqlite3.sqlite_version

    def probe(env):
        out = {"python": py, "sqlite": sq}
        if _is_hook_env(env):
            out.update(hook_over)
        return out
    return probe


# -- C1 -------------------------------------------------------------------------------------------------

def test_ld_library_path_passes_through_when_present_and_is_absent_otherwise(tool, tmp_path, monkeypatch):
    """C1. Mutation: drop the pass-through (cell red); or pass it as an empty string when unset (second half red)."""
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/newer-sqlite/lib")
    assert _rig(tool, tmp_path).env["LD_LIBRARY_PATH"] == "/opt/newer-sqlite/lib"
    monkeypatch.delenv("LD_LIBRARY_PATH")
    assert "LD_LIBRARY_PATH" not in _rig(tool, tmp_path / "second").env


def test_the_pass_through_adds_no_other_variable(tool, tmp_path, monkeypatch):
    """C1. Mutation: copy the whole driver environment into the rig (this cell red)."""
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    base = set(_rig(tool, tmp_path).env)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/x")
    monkeypatch.setenv("SOME_OTHER_DRIVER_VARIABLE", "1")
    assert set(_rig(tool, tmp_path / "second").env) - base == {"LD_LIBRARY_PATH"}


# -- C2 -------------------------------------------------------------------------------------------------

def test_a_real_probe_returns_this_interpreters_python_and_sqlite(tool):
    """C2. Mutation: probe with a different interpreter, or print the wrong attribute."""
    got = tool.probe_child_build(dict(os.environ))
    assert got == {"python": sys.version.split()[0], "sqlite": tool.sqlite3.sqlite_version}


@pytest.mark.parametrize("plant,why", [
    ("sqlite3.py", "raise ImportError('planted: no sqlite3 here')\n"),   # the probe child exits non-zero
    ("sitecustomize.py", "print('extra')\n"),                            # the probe child prints three words
    # #4994: the two right words, then exit 3. The cases above also fail the word count, so only this one
    # shows the returncode half working on its own.
    ("sitecustomize.py", "import atexit, os, sys\natexit.register(lambda: (sys.stdout.flush(), os._exit(3)))\n"),
])
def test_a_probe_child_that_fails_or_prints_garbage_refuses(tool, tmp_path, plant, why):
    """A probe that cannot report is not a matching build. Mutation: drop the `returncode != 0 or len(parts) != 2`
    check (the bad output is parsed, or an IndexError escapes instead of WrongBuild) -> red. Drop only the
    `returncode != 0` half -> the third case red; drop only the `len(parts) != 2` half -> the second case red."""
    d = tmp_path / "plant"
    d.mkdir()
    (d / plant).write_text(why)
    env = dict(os.environ, PYTHONPATH=str(d))
    with pytest.raises(tool.WrongBuild, match="probe child failed"):
        tool.probe_child_build(env)


def test_the_build_check_reports_hook_child_and_owner_child_on_a_matching_host(tool, tmp_path):
    """C2. Mutation: leave `hook_child` or `owner_child` out of the block it returns."""
    rig = _rig(tool, tmp_path)
    block = tool.check_session_start_builds(rig, tool.owner_env(rig.home))
    want = {"python": sys.version.split()[0], "sqlite": tool.sqlite3.sqlite_version}
    assert block == {"hook_child": want, "owner_child": want}


def test_the_owner_env_is_the_dict_the_owner_is_started_with(tool, tmp_path, monkeypatch):
    """C2. Mutation: build the probe's owner env differently from launch_owner's."""
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/newer-sqlite/lib")
    monkeypatch.setenv("ENGRAM_OWNER_ALLOW_DYNAMIC_TEMPLATES", "1")
    env = tool.owner_env(tmp_path)
    assert env["ENGRAM_HOME"] == str(tmp_path) and env["LD_LIBRARY_PATH"] == "/opt/newer-sqlite/lib"
    assert "ENGRAM_OWNER_ALLOW_DYNAMIC_TEMPLATES" not in env


# -- C3 / C4: the refusal, before any fire ----------------------------------------------------------------

def _run_measure_session_start(tool, tmp_path, monkeypatch, probe):
    """measure(hook='session-start') with the owner, the store and every FIRE stubbed so the run reaches only the
    build check. Any fire attempt raises AssertionError, so a refusal that came AFTER a fire is not a WrongBuild."""
    def fire_attempt(*a, **k):
        raise AssertionError("a hook fire happened")

    home = tmp_path / "store-home"
    home.mkdir()

    class _Proc:
        pid = os.getpid()

    class _Handle:
        proc = _Proc()

        def stop(self):
            pass

    monkeypatch.setattr(tool, "make_test_store", lambda **kw: home)
    monkeypatch.setattr(tool, "_seed_session_start_fixture", lambda h: None)
    monkeypatch.setattr(tool, "launch_owner", lambda h: _Handle())
    monkeypatch.setattr(tool, "probe_child_build", probe)
    monkeypatch.setattr(tool, "session_start_sanity", fire_attempt)
    monkeypatch.setattr(tool.SessionStartRig, "fire", fire_attempt)
    monkeypatch.setattr(tool.SessionStartRig, "run_driver", fire_attempt)
    monkeypatch.setattr(tool, "_owner_command_line", lambda pid: b"")
    tool.measure(n=1, nodes=1, people=1, warmup=0, hook="session-start")


def test_a_hook_child_with_another_sqlite_refuses_before_any_fire(tool, tmp_path, monkeypatch):
    """C3. Mutations: probe only the owner child (not the hook child) -> no refusal; check AFTER the timed fires ->
    the stubbed fire raises AssertionError before WrongBuild can (the 'no fire happened' proof)."""
    probe = _fake_probe(tool, sqlite="0.0.1")
    with pytest.raises(tool.WrongBuild) as exc:
        _run_measure_session_start(tool, tmp_path, monkeypatch, probe)
    real = tool.sqlite3.sqlite_version
    assert str(exc.value) == f"wrong build -- driver sqlite {real}, hook child 0.0.1, owner child {real}"


def test_a_hook_child_with_another_python_refuses_too(tool, tmp_path, monkeypatch):
    """C4. Mutation: compare SQLite only (the run proceeds, no WrongBuild)."""
    driver_py = sys.version.split()[0]
    probe = _fake_probe(tool, python="9.9.9")
    with pytest.raises(tool.WrongBuild) as exc:
        _run_measure_session_start(tool, tmp_path, monkeypatch, probe)
    assert str(exc.value) == f"wrong build -- driver python {driver_py}, hook child 9.9.9, owner child {driver_py}"


def test_an_owner_child_with_another_sqlite_refuses(tool, tmp_path, monkeypatch):
    """C3. Mutation: probe only the hook child."""
    def probe(env):
        return {"python": sys.version.split()[0], "sqlite": "0.0.1" if not _is_hook_env(env) else tool.sqlite3.sqlite_version}
    with pytest.raises(tool.WrongBuild) as exc:
        _run_measure_session_start(tool, tmp_path, monkeypatch, probe)
    assert "owner child 0.0.1" in str(exc.value)


def test_both_children_agreeing_with_each_other_but_not_the_driver_refuses(tool, tmp_path, monkeypatch):
    """C3. The driver's version is the one the run records, so it is the reference: children that agree only with
    each other (say, a wrapper dropped the library path for both) are still a wrong build. Mutation: compare the
    two children with each other but not with the driver (the run proceeds, no WrongBuild)."""
    def probe(env):
        return {"python": sys.version.split()[0], "sqlite": "0.0.1"}
    with pytest.raises(tool.WrongBuild) as exc:
        _run_measure_session_start(tool, tmp_path, monkeypatch, probe)
    real = tool.sqlite3.sqlite_version
    assert str(exc.value) == f"wrong build -- driver sqlite {real}, hook child 0.0.1, owner child 0.0.1"


def test_a_matching_host_is_not_refused_before_the_first_fire(tool, tmp_path, monkeypatch):
    """C3 inverse. Mutation: refuse unconditionally (this cell red). The first fire attempt is reached."""
    with pytest.raises(AssertionError, match="a hook fire happened"):
        _run_measure_session_start(tool, tmp_path, monkeypatch, _fake_probe(tool))


# -- C3 / C5 through main() -------------------------------------------------------------------------------

def _main_with_wrong_build_child(tool, monkeypatch, argv):
    """main() over a layout child that dies the way a refusing measure() does: a traceback whose last line is
    `WrongBuild: wrong build -- ...`."""
    detail = "wrong build -- driver sqlite 3.53.0, hook child 3.45.1, owner child 3.53.0"
    stderr = f"Traceback (most recent call last):\n  File \"x\", line 1, in <module>\nWrongBuild: {detail}\n"

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(tool, "_run_in_own_group", run)
    monkeypatch.setattr(tool, "format_layouts", lambda results: "")
    return tool.main(argv), detail


def test_main_exits_6_with_one_stderr_line_naming_the_three_versions(tool, monkeypatch, capsys):
    """C3. Mutation: map WrongBuild to exit 4 (or 1), or print nothing."""
    code, detail = _main_with_wrong_build_child(tool, monkeypatch, ["--hook", "session-start", "--layout", "source"])
    err = capsys.readouterr().err.strip().splitlines()
    assert code == tool.EXIT_WRONG_BUILD == 6
    assert len(err) == 1 and detail in err[0], err


def test_a_wrong_build_run_appends_one_not_emitted_ledger_line(tool, monkeypatch, tmp_path, capsys):
    """C5. Mutation: skip the ledger append."""
    runs = tmp_path / "runs"
    code, detail = _main_with_wrong_build_child(
        tool, monkeypatch, ["--hook", "session-start", "--layout", "source", "--emit-runs", str(runs)])
    assert code == 6
    ledgers = list(runs.glob("*-attempts.jsonl"))
    assert len(ledgers) == 1, ledgers
    lines = [json.loads(ln) for ln in ledgers[0].read_text().splitlines() if ln.strip()]
    assert len(lines) == 1
    assert lines[0]["emitted"] is False
    assert lines[0]["reason"] == "wrong_build: driver sqlite 3.53.0, hook child 3.45.1, owner child 3.53.0"
    assert not [p for p in runs.glob("*.jsonl") if not p.name.endswith("-attempts.jsonl")]


def test_without_emit_runs_nothing_is_written(tool, monkeypatch, tmp_path, capsys):
    """C5 inverse. Mutation: write the ledger without --emit-runs."""
    monkeypatch.chdir(tmp_path)
    code, _ = _main_with_wrong_build_child(tool, monkeypatch, ["--hook", "session-start", "--layout", "source"])
    assert code == 6 and list(tmp_path.rglob("*.jsonl")) == []


def test_exit_code_6_is_in_the_docstring(tool):
    """C3. Mutation: leave the exit-code paragraph at 0-5."""
    assert "6 a wrong build" in tool.__doc__ and "EXIT_WRONG_BUILD" in tool.__doc__


# -- C6 -------------------------------------------------------------------------------------------------

class _ExitedProc:
    """A Popen stand-in that has already exited: launch_owner stops at once, the cold row's hook returns no output."""
    returncode = 1

    def poll(self):
        return 1

    def communicate(self, *a, **kw):
        return "", ""


def _spy_spawns(tool, monkeypatch):
    """Record the env of every subprocess.run / Popen the tool makes; start nothing."""
    seen = []

    def fake_run(argv, *a, env=None, **kw):
        seen.append(env)
        if len(argv) == 3 and str(argv[1]).endswith("ss_driver.py"):
            Path(json.loads(argv[2])["out"]).write_text("{}")   # run_driver reads its out file back
        return subprocess.CompletedProcess(argv, 0, "", "")

    def fake_popen(argv, *a, env=None, **kw):
        seen.append(env)
        return _ExitedProc()

    monkeypatch.setattr(tool.subprocess, "run", fake_run)
    monkeypatch.setattr(tool.subprocess, "Popen", fake_popen)
    return seen


def _spawn_fire(tool, rig, home):
    rig.fire("sid-c6")
    return ["hook"]


def _spawn_run_driver(tool, rig, home):
    rig.run_driver("sid-c6")
    return ["hook"]


def _spawn_launch_owner(tool, rig, home):
    with pytest.raises(RuntimeError, match="owner exited early"):
        tool.launch_owner(home)
    return ["owner"]


def _spawn_cold_row(tool, rig, home):
    tool._cold_row(rig, home, 1, {})
    return ["owner", "hook"]   # the cold row starts the owner, then the hook, in the same instant


@pytest.mark.parametrize("spawn", [_spawn_fire, _spawn_run_driver, _spawn_launch_owner, _spawn_cold_row],
                         ids=["fire", "run_driver", "launch_owner", "cold_row"])
def test_every_spawn_site_starts_its_child_with_the_environment_the_check_probed(tool, tmp_path, monkeypatch, spawn):
    """C6. The build check probes `rig.env` and `owner_env(home)`; a site that builds its own env would start a child
    the check never saw (the LD_LIBRARY_PATH bug again, one site at a time). Mutation, per site: `env=dict(os.environ)`
    at the fire, run_driver, the cold row's hook, launch_owner or the cold row's owner -> that site's cell red."""
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/sqlite-new/lib")
    rig = _rig(tool, tmp_path)
    home = rig.home
    seen = _spy_spawns(tool, monkeypatch)
    kinds = spawn(tool, rig, home)
    expected = {"hook": rig.env, "owner": tool.owner_env(home)}
    assert len(seen) == len(kinds), seen
    for kind, env in zip(kinds, seen):
        assert env == expected[kind], (kind, env)


# ---- #4997: the session-start table names both build children --------------------------------------------

def _table_result(hook, **env_extra):
    rows = [{"arm": a, "path": p, "n": 20, "p50_ms": 1.0 if p == "baseline" else 0.9, "p99_ms": 2.0,
             "mean_ms": 1.0, "min_ms": 0.5}
            for a in ("sequential", "contended", "cold-cache") for p in ("baseline", "owner")]
    return {"rows": rows, "n": 20, "warmup": 5, "hook": hook, "answers_match": True, "answer_size": 10,
            "answer_count": 3, "people_count": 3, "node_count": 300, "db_bytes": 1000, "owner_pid": 1,
            "owner_cmdline": "engramd_owner", "journal_mode": "wal", "cold_cache_evicts": True,
            "env": {"platform": "p", "cpus": 2, "python": "3.12.1", "sqlite": "3.40.0", **env_extra},
            "exclusion": False, "probe_dir_live": True, "recall_reached": True, "stdout_match": True,
            "opens_flag_on": 0, "opens_flag_off": 5, "open_violations": [], "remainder_opens_flag_on": 0,
            "layout": "installed", "layout_root": "/r", "parent_walk_calls": 0,
            "calibration_opens_on": 0, "calibration_opens_off": 1,
            "readers_reached_off": [], "readers_reached_on": []}


_HOST_PREFIX = "Host: p (2 CPUs) | Python 3.12.1 | SQLite 3.40.0"
_CHILDREN_LINE = ("Build children: hook child Python 3.13.2 | SQLite 3.53.0; "
                  "owner child Python 3.12.7 | SQLite 3.45.1")


def test_c7_session_start_table_names_each_child_with_its_own_build(tool):
    """C7. The session-start table carries one `Build children` line right after the host line, each child's own
    values. Mutations: drop the hook-child part; drop the owner-child part; print the driver's values instead of
    the children's; swap hook and owner -> red."""
    table = tool.format_table(_table_result(
        "session-start",
        hook_child={"python": "3.13.2", "sqlite": "3.53.0"},
        owner_child={"python": "3.12.7", "sqlite": "3.45.1"}))
    lines = table.splitlines()
    assert lines[0].startswith(_HOST_PREFIX)
    assert lines[1] == _CHILDREN_LINE
    assert table.count("Build children") == 1


def test_c8_session_start_table_says_not_recorded_when_a_child_is_missing(tool):
    """C8. A session-start result without `hook_child` (or without `owner_child`) prints `Build children: not
    recorded` and does not raise. Mutations: index the key directly (KeyError); print a half line -> red."""
    for env in ({"owner_child": {"python": "3.12.7", "sqlite": "3.45.1"}},
                {"hook_child": {"python": "3.13.2", "sqlite": "3.53.0"}},
                {}):
        lines = tool.format_table(_table_result("session-start", **env)).splitlines()
        assert lines[0].startswith(_HOST_PREFIX)
        assert lines[1] == "Build children: not recorded"


def test_c8_session_start_table_marks_a_missing_child_field_and_a_non_dict_child(tool):
    """C8 (continued). A child present but missing a field prints `?` for that field only, and a child that is
    not a dict counts as not recorded; neither raises. Mutations: index a field directly (KeyError); test the
    children for None instead of dict (AttributeError on a str child) -> red."""
    cases = [({"sqlite": "3.53.0"}, {"sqlite": "3.45.1"},
              "Build children: hook child Python ? | SQLite 3.53.0; owner child Python ? | SQLite 3.45.1"),
             ({"python": "3.13.2"}, {"python": "3.12.7"},
              "Build children: hook child Python 3.13.2 | SQLite ?; owner child Python 3.12.7 | SQLite ?")]
    for hook_child, owner_child, expected in cases:
        lines = tool.format_table(_table_result(
            "session-start", hook_child=hook_child, owner_child=owner_child)).splitlines()
        assert lines[1] == expected
    lines = tool.format_table(_table_result(
        "session-start", hook_child="3.13.2", owner_child={"python": "3.12.7", "sqlite": "3.45.1"})).splitlines()
    assert lines[1] == "Build children: not recorded"


@pytest.mark.parametrize("hook", ["tripwire", "stop", "surface", "user-identity"])
def test_c9_other_hooks_print_no_build_children_line(tool, hook):
    """C9. Only session-start gets the line, even when the children are in `env`; the host line stays first.
    Mutation: print the line for every hook -> red."""
    table = tool.format_table(_table_result(
        hook, hook_child={"python": "3.13.2", "sqlite": "3.53.0"},
        owner_child={"python": "3.12.7", "sqlite": "3.45.1"}))
    assert "Build children" not in table
    assert table.splitlines()[0].startswith(_HOST_PREFIX)


# -- #5391: the run's own environment ----------------------------------------------------------------------

def test_the_children_stay_apart_when_the_run_sets_the_bytecode_flag():
    """#5391. The three cells that need the two children apart, run in a child pytest with the variable set.
    Mutation: take the removal out of the autouse fixture (the three cells fail in the child, this cell red)."""
    cells = (test_a_hook_child_with_another_sqlite_refuses_before_any_fire,
             test_a_hook_child_with_another_python_refuses_too,
             test_an_owner_child_with_another_sqlite_refuses)
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        *(f"{__file__}::{c.__name__}" for c in cells)],
                       env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTEST_ADDOPTS=""), cwd=REPO_ROOT,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0 and "3 passed" in p.stdout, p.stdout + p.stderr
