"""Contract tests for #4997, the record half: the A6 run record optionally carries the build children.
Written BEFORE the implementation.

The design owner's ruling: the run record may gain an optional `children` object (`hook_child` and
`owner_child`, each `python` and `sqlite`), written only by the session-start arm, key absent elsewhere; not
packed into `build`; the attempts ledger unchanged. Cell R6 is the test of the ruling's reading: a record
with children passes `read_runs_jsonl` and `judge_cell` at the pinned metricgate tag.

The contract:

  * `append_run_record(..., children=None)`: None writes the exact pre-change line (no `children` key);
    a dict with exactly `hook_child` and `owner_child`, each a dict with exactly `python` and `sqlite` as
    non-empty strings, is written as the LAST key; any other shape is a ValueError naming it, raised before
    the file is touched;
  * `emit_gate_runs(hook="session-start")` passes `children` from the gate cell's env to both path files;
    every other hook leaves the key absent; a session-start env lacking a child (or a field) is refused as
    `([], reason)` with nothing written and `out_dir` not created.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "engramd_a6_latency.py"
ADAPTER_PATH = REPO_ROOT / "src" / "engram" / "tools" / "metricgate_adapter.py"
END = datetime.datetime(2026, 10, 31, 15, 30, 45, tzinfo=datetime.timezone.utc)
CTX = dict(host="seat-a", build="build-under-test", load="0.31")
SQLITE = "3.45.1"
KW = dict(run_id="r1", ts="2026-10-31T15:00:00Z", stat=10.0, host="h", build="b", load="0.1")
CHILDREN = {"hook_child": {"python": "3.12.4", "sqlite": "3.45.1"},
            "owner_child": {"python": "3.12.5", "sqlite": "3.45.2"}}
NEUTRAL = [(10.0, 10.02), (10.1, 10.08), (9.9, 9.93), (10.05, 10.04), (9.95, 9.97), (10.02, 10.0)]


@pytest.fixture(autouse=True, scope="module")
def _restore_sys_path_and_tools():
    saved_path = list(sys.path)
    saved_tools = {k: v for k, v in sys.modules.items() if k == "tools" or k.startswith("tools.")}
    yield
    sys.path[:] = saved_path
    for key in list(sys.modules):
        if (key == "tools" or key.startswith("tools.")) and key not in saved_tools:
            del sys.modules[key]
    sys.modules.update(saved_tools)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load("engramd_a6_latency_children_cells", TOOL_PATH)


@pytest.fixture()
def adapter(tool, monkeypatch):
    mod = _load("metricgate_adapter_children_cells", ADAPTER_PATH)
    monkeypatch.setattr(tool, "_load_adapter", lambda: mod)
    return mod


def _rows(base_p50, owner_p50):
    out = []
    for arm, k in (("sequential", 1.0), ("contended", 1.7), ("cold-cache", 2.1)):
        for path, p50 in (("baseline", base_p50), ("owner", owner_p50)):
            out.append({"arm": arm, "path": path, "n": 300, "p50_ms": p50 * k})
    return out


def _cell(hook="session-start", env_extra=None, base=10.0, owner=9.5):
    env = {"platform": "x", "cpus": 4, "python": "3.12", "sqlite": SQLITE}
    env.update(CHILDREN if env_extra is None else env_extra)
    return {"hook": hook, "layout": "installed", "rows": _rows(base, owner), "answers_match": True, "n": 300,
            "env": env}


def _emit(tool, results, out_dir, hook="session-start"):
    return tool.emit_gate_runs(results, hook=hook, exclusion=False, store_is_copy=True, out_dir=out_dir,
                               end=END, **CTX)


def _lines(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()]


# --- R1: no children, the exact pre-change line ---------------------------------------------------------------

def test_r1_no_children_writes_the_exact_pre_change_line(adapter, tmp_path):
    """Mutation: write `children` even when None (as null), or change the key order -> red."""
    f = tmp_path / "x.jsonl"
    adapter.append_run_record(f, **KW)
    assert f.read_text(encoding="utf-8") == (
        '{"run_id": "r1", "ts": "2026-10-31T15:00:00Z", "stat": 10.0, "host": "h", "build": "b", '
        '"load": "0.1"}\n')


# --- R2: valid children is the last key -----------------------------------------------------------------------

def test_r2_valid_children_is_written_as_the_last_key_with_the_exact_values(adapter, tmp_path):
    """Mutation: put `children` before `load`, drop a field, or alter a value -> red."""
    f = tmp_path / "x.jsonl"
    adapter.append_run_record(f, children=CHILDREN, **KW)
    rec = json.loads(f.read_text(encoding="utf-8"))
    assert list(rec) == ["run_id", "ts", "stat", "host", "build", "load", "children"]
    assert rec["children"] == CHILDREN
    assert list(rec["children"]) == ["hook_child", "owner_child"]


# --- R3: malformed shapes refuse before the file is touched ----------------------------------------------------

def _mut(**changes):
    out = json.loads(json.dumps(CHILDREN))
    for key, val in changes.items():
        out[key] = val
    return out


BAD = {
    "not-a-dict": ["hook_child python sqlite"],
    "missing-owner": {"hook_child": CHILDREN["hook_child"]},
    "extra-top-key": _mut(third={"python": "3", "sqlite": "3"}),
    "child-missing-sqlite": _mut(owner_child={"python": "3.12.5"}),
    "child-extra-key": _mut(owner_child={"python": "3.12.5", "sqlite": "3.45.2", "extra": "x"}),
    "non-string-value": _mut(owner_child={"python": "3.12.5", "sqlite": 3.45}),
    "empty-string-value": _mut(hook_child={"python": "", "sqlite": "3.45.1"}),
}


@pytest.mark.parametrize("bad", list(BAD), ids=list(BAD))
def test_r3_a_malformed_children_is_a_value_error_and_the_file_is_not_created(adapter, tmp_path, bad):
    """Mutation: skip the shape check, or validate after opening the file -> red."""
    f = tmp_path / "x.jsonl"
    with pytest.raises(ValueError, match="children"):
        adapter.append_run_record(f, children=BAD[bad], **KW)
    assert not f.exists()


# --- R4: the emitter, session-start vs another hook ------------------------------------------------------------

def test_r4_session_start_writes_children_to_both_path_files(tool, adapter, tmp_path):
    """Mutation: write them to one file only, or pass the wrong child -> red."""
    paths, why = _emit(tool, [_cell()], tmp_path / "runs")
    assert why is None and len(paths) == 2
    for p in paths:
        assert _lines(p)[0]["children"] == CHILDREN


def test_r4_children_are_only_python_and_sqlite_of_the_two_children(tool, adapter, tmp_path):
    """The env's child entries may carry other keys; the record keeps python and sqlite only."""
    extra = {k: dict(v, noise="n") for k, v in CHILDREN.items()}
    paths, why = _emit(tool, [_cell(env_extra=extra)], tmp_path / "runs")
    assert why is None
    assert _lines(paths[0])[0]["children"] == CHILDREN


def test_r4_another_hook_leaves_the_key_absent_even_with_the_same_env(tool, adapter, tmp_path):
    """Mutation: pass children for every hook -> red."""
    paths, why = _emit(tool, [_cell(hook="stop")], tmp_path / "runs", hook="stop")
    assert why is None and len(paths) == 2
    for p in paths:
        assert "children" not in _lines(p)[0]


# --- R5: a session-start env lacking a child is refused ---------------------------------------------------------

MISSING = {
    "no-hook-child": {"owner_child": CHILDREN["owner_child"]},
    "no-owner-child": {"hook_child": CHILDREN["hook_child"]},
    "neither": {},
    "child-lacks-sqlite": {"hook_child": {"python": "3.12.4"}, "owner_child": CHILDREN["owner_child"]},
    "child-lacks-python": {"hook_child": CHILDREN["hook_child"], "owner_child": {"sqlite": "3.45.2"}},
    # #5004: a field that is present but empty, not missing (the tool-side non-empty branch).
    "child-empty-sqlite": {"hook_child": {"python": "3.12.4", "sqlite": ""}, "owner_child": CHILDREN["owner_child"]},
}


@pytest.mark.parametrize("miss", list(MISSING), ids=list(MISSING))
def test_r5_session_start_without_a_child_is_refused_and_writes_nothing(tool, adapter, tmp_path, miss):
    """Mutation: emit the session-start run without children when the env lacks them -> red."""
    out = tmp_path / "runs"
    paths, why = _emit(tool, [_cell(env_extra=MISSING[miss])], out)
    assert paths == []
    assert isinstance(why, str) and why and "\n" not in why
    assert "child" in why
    assert not out.exists()


# --- R6: the design owner's cell, at the pinned metricgate tag -------------------------------------------------

def test_r6_records_with_children_pass_read_runs_jsonl_and_judge_cell(adapter, tmp_path):
    mg = pytest.importorskip("metricgate")
    gate_obj = mg.preregister({
        "metric": "sequential p50 per run (ms), owner path vs baseline path", "unit": "ms",
        "population": "installed layout, real-store copy", "instrument": "planted", "instrument_version": "t",
        "design": "paired interleaved", "unit_of_analysis": "run", "n_planned": 6, "margin": 0.03,
        "block_bound": 0.10, "scale": "log_ratio", "direction": "lower_is_better", "paired": True,
        "alpha": 0.05, "verdict_rule": "planted", "deciders": {"trade_off": "the design owner"}})
    gate = tmp_path / "gate-real.json"
    gate.write_text(json.dumps(gate_obj), encoding="utf-8")
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    for i, (x, y) in enumerate(NEUTRAL):
        rid = f"2026103{i}"
        ts = f"2026-10-31T0{i}:00:00Z"
        adapter.append_run_record(a, run_id=rid, ts=ts, stat=x, host="h", build="b", load="0.1",
                                  children=CHILDREN)
        adapter.append_run_record(b, run_id=rid, ts=ts, stat=y, host="h", build="b", load="0.1",
                                  children=CHILDREN)
    for f in (a, b):
        runs = mg.read_runs_jsonl(f)
        assert len(runs) == len(NEUTRAL)
        raw = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
        assert all(r["children"] == CHILDREN for r in raw)
        # whether the parsed run objects keep unknown keys is the library's business; recorded, not asserted
        print("read_runs_jsonl element type:", type(runs[0]).__name__, runs[0])
    verdict, md = adapter.judge_cell(gate, a, b)
    assert isinstance(verdict, str) and verdict and isinstance(md, str)


# --- R7: the refusal reaches the attempts ledger, not only emit_gate_runs --------------------------------------

def _epilogue(tool, results, out_dir):
    return tool.metricgate_epilogue(results, hook="session-start", exclusion=False, store_is_copy=True,
                                    emit_dir=out_dir, gate_path=None, end=END,
                                    context=(CTX["host"], CTX["build"], CTX["load"]))


def _attempts(tool, out_dir):
    path = tool.attempts_ledger_path(out_dir, "session-start", SQLITE, False)
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("miss", ["no-hook-child", "child-lacks-sqlite", "child-empty-sqlite"])
def test_r7_a_session_start_run_without_children_is_a_refused_attempt(tool, adapter, tmp_path, monkeypatch, miss):
    """The epilogue writes the ledger line BEFORE the records, so the children refusal has to be known there too:
    the line says not emitted, reason `no_build_children`, and no record file exists. The per-hook contract
    checks are stubbed so this cell isolates the emission refusal. Mutation: drop the children check from
    `_emission_refusal` -> the ledger says emitted with no records behind it -> red."""
    monkeypatch.setattr(tool, "hook_contract_violations", lambda hook, results: [])
    out = tmp_path / "runs"
    _epilogue(tool, [_cell(env_extra=MISSING[miss])], out)
    (line,) = _attempts(tool, out)
    assert line["emitted"] is False
    assert line["reason"] == "no_build_children"
    assert not list(out.glob("*-baseline.jsonl")) and not list(out.glob("*-owner.jsonl"))


def test_r7_control_with_children_the_attempt_is_emitted_and_records_exist(tool, adapter, tmp_path, monkeypatch):
    """Positive control for R7: the same epilogue with both children emits, so R7's red cannot come from the
    stub or the fixture."""
    monkeypatch.setattr(tool, "hook_contract_violations", lambda hook, results: [])
    out = tmp_path / "runs"
    _epilogue(tool, [_cell()], out)
    (line,) = _attempts(tool, out)
    assert line["emitted"] is True and line["reason"] is None
    (rec,) = _lines(next(out.glob("*-baseline.jsonl")))
    assert rec["children"] == CHILDREN
