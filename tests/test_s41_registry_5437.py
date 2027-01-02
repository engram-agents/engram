"""S-4.1 cells, part 1 (#5437): the module, the registries and the owner's op tables.

Written BEFORE the implementation. The names asserted here are listed in `_s41_harness`.
"""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, BEFORE_WRITE_PATHS, EXPECTED, FIELD_CLASS_NAMES, FLAG_KEY, NOOPS,
                          RETRY_CLASS_NAMES, SCENARIOS, SRC, TESTS, Env, leaf_paths, path_matches, tool_writes)
from _s42_harness import EXPECTED as FOCUS_WRITE_NAMES  # the six focus writes (#5449), by name
from _s43_harness import (ax_plain, cj_plain, cs_plain, ct_plain, df_plain, dv_plain, fl_plain, gl_plain, gt_full, ls_plain,
                          plain, pn_plain, tk_goal, ts_plain)  # one creating payload per create tool

SCHEMA_PINS = TESTS / "fixtures" / "s41_tool_schema_5437.json"


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


# --- the flag (control: green before and after) ---------------------------------------------------------------


def test_control_the_flag_is_off_by_default(tmp_path):
    """CONTROL. `engramd.updates_via_owner` is not in DEFAULT_ON and an unwritten or unusable config reads OFF.
    Mutant: adding the key to DEFAULT_ON turns this red."""
    import engramd_owner_flags as flags

    assert FLAG_KEY not in flags.DEFAULT_ON
    missing = tmp_path / "config.json"
    assert flags.flag_on(FLAG_KEY, missing) is False
    missing.write_text("{not json")
    assert flags.flag_on(FLAG_KEY, missing) is False


# --- the wrappers keep their schema (control) ------------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_control_the_server_wrapper_keeps_name_signature_and_docstring(tool):
    """CONTROL. The decorated wrapper in `server.py` keeps what the agent's tool schema is built from (pins
    captured before the move)."""
    tree = ast.parse((SRC / "server.py").read_text(encoding="utf-8"))
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == tool]
    assert len(fns) == 1, tool
    pin = json.loads(SCHEMA_PINS.read_text())[tool]
    assert ast.unparse(fns[0].args) == pin["signature"]
    assert (ast.unparse(fns[0].returns) if fns[0].returns else None) == pin["returns"]
    assert hashlib.sha256(ast.get_docstring(fns[0], clean=False).encode()).hexdigest() == pin["docstring_sha256"]


# --- the module ----------------------------------------------------------------------------------------------


def test_the_module_names_exactly_the_fourteen_tools(env):
    """The fourteen, and the recall-summaries op (#5473), which the owner serves as a tool write that carries a
    vector block (its own tests are in test_s43_summaries_owner_5473.py)."""
    assert set(tool_writes().TOOL_WRITES) == EXPECTED | {"engram_set_recall_summaries"}


def test_the_module_imports_neither_server_nor_fastmcp():
    """The owner imports the module, so it must stay free of the MCP stack (checked in a fresh interpreter).
    Mutant: `import server` in the module."""
    tool_writes_exists = (SRC / "engram_tool_writes.py").exists()
    assert tool_writes_exists, "src/engram/engram_tool_writes.py does not exist"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import engram_tool_writes; "
            "print(sorted(m for m in sys.modules if m == 'server' or m.split('.')[0] == 'fastmcp'))")
    out = subprocess.run([sys.executable, "-c", code, str(SRC)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "[]", out.stdout


# --- the owner's op tables (security pin 1) ----------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_pin1_every_op_is_a_recording_write_method_with_a_minimal_form(env, tool):
    """Security pin 1: in the owner op set, in RECORDING_OPS, with a MINIMAL_FORMS entry, registered as a
    `write`. Mutant: dropping the op from any one table."""
    assert tool in env.eo.WRITE_METHODS, f"{tool} is not in the owner's WRITE_METHODS"
    assert tool in env.lg.RECORDING_OPS, f"{tool} is not a recording op"
    assert tool in env.lg.MINIMAL_FORMS, f"{tool} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert tool in o._methods and o._method_kinds.get(tool) == "write"


def test_pin1_the_ledger_classifies_every_write_method_exactly_once(env):
    """CONTROL for pin 1: every WRITE_METHODS member is recording or off the ledger, never both."""
    recording, off = set(env.lg.RECORDING_OPS), set(env.lg.OFF_LEDGER_OPS)
    assert not recording & off and recording | off == set(env.eo.WRITE_METHODS)


def test_the_registries_cover_the_recording_ops_of_this_unit(env):
    """The op list is generated: the owner's write methods that are tool names are exactly the module's
    registry, so an op added to one and not the other fails. (Today's write methods are not tool names.)"""
    named = {m for m in env.eo.WRITE_METHODS if m.startswith("engram_")}
    assert named, "no tool op is in the owner's WRITE_METHODS"
    assert named == set(tool_writes().TOOL_WRITES) | FOCUS_WRITE_NAMES | set(tool_writes().CREATE_WRITES)


# --- retry classes (failure shape b, c, d) ----------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_b_every_op_has_a_declared_retry_class_and_a_read_tool(env, scen):
    """Failure-shape cell b: an op with no declared class fails. `READ_TOOLS` names the read tool its failure
    text points to, and that tool exists on the server."""
    tw = tool_writes()
    assert scen.tool in tw.RETRY_CLASSES, scen.tool
    assert tw.retry_class(scen.tool, scen.payload(env.ids)) in RETRY_CLASS_NAMES
    read_tool = tw.READ_TOOLS[scen.tool]
    assert read_tool.startswith("engram_") and callable(getattr(env.srv, read_tool, None)), read_tool


def test_c_update_task_has_two_retry_classes(env):
    """Failure-shape cell c: with a note the op appends a history entry; without one it only sets fields.
    Mutant: one class for the tool whatever the payload."""
    tw = tool_writes()
    task = env.ids["task"]
    assert tw.retry_class("engram_update_task", {"task_id": task, "new_status": "done", "note": "n"}) == "appends"
    assert tw.retry_class("engram_update_task", {"task_id": task, "new_status": "done"}) == "converges"
    assert tw.retry_class("engram_update_task", {"task_id": task, "new_status": "done", "note": ""}) == "converges"


@pytest.mark.parametrize("tool,cls", [
    ("engram_add_special_moment", "appends"),
    ("engram_add_edge", "refused_if_landed"),
    ("engram_remove_edge", "refused_if_landed"),
    ("engram_retype_edge", "refused_if_landed"),
])
def test_the_classes_the_failure_shape_note_names(env, tool, cls):
    """The note names these outright. The other ops' classes are the builder's read of what they write."""
    payload = next(s for s in SCENARIOS if s.tool == tool).payload(env.ids)
    assert tool_writes().retry_class(tool, payload) == cls


# --- reply field classes and post-commit membership (generated) ------------------------------------------------


def _flag_off_replies(env):
    """(tool, reply dict) for every scenario and no-op, each on its own copy of the store, flag OFF."""
    for name, tool, payload in [(s.name, s.tool, s.payload) for s in SCENARIOS] + NOOPS:
        env.arm()
        env.set_flag(ABSENT)
        yield name, tool, json.loads(env.call(tool, env.text(payload)))


def test_control_every_scenario_succeeds_with_the_flag_off(env):
    """CONTROL. The fixture store and the payloads are good: no scenario or no-op answers an error today."""
    bad = {n: r for n, _, r in _flag_off_replies(env) if "error" in r or "refusal" in r}
    assert not bad, bad


@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_every_reply_field_has_one_declared_class(env, tool):
    """Field walk: every leaf of every success reply of the op is covered by a declared class (`echo`,
    `store_read`, `scalar`). `cache_rebuild` is a post-commit part and needs none. The before-write paths
    (BEFORE_WRITE_PATHS) are left out: no class fits them and none may be invented.
    Mutant: an undeclared text field in any reply."""
    declared = tool_writes().REPLY_FIELDS[tool]
    assert declared and set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    undeclared = set()
    for _, t, reply in _flag_off_replies(env):
        if t != tool:
            continue
        for path, _value in leaf_paths(reply):
            if path.split(".")[0] == "cache_rebuild":
                continue
            if any(path_matches(p, path) for p in BEFORE_WRITE_PATHS.get(tool, ())):
                continue
            if not any(path_matches(p, path) for p in declared):
                undeclared.add(path)
    assert not undeclared, sorted(undeclared)


def test_post_commit_membership_is_generated_from_what_the_bodies_do(env, monkeypatch):
    """Which tools have a post-commit part is measured, not listed: every tool whose body reaches a cache write
    or the enactment reset (flag OFF) is in POST_COMMIT_TOOLS, and no other. Mutant: a tool with a rebuild
    missing from the registry. The creating tools are measured too, each on one payload that creates."""
    creates = {"engram_ask": plain, "engram_goal_tension": gt_full, "engram_add_conjecture": cj_plain,
               "engram_contradict": ct_plain,
               "engram_add_axiom": ax_plain, "engram_add_definition": df_plain, "engram_add_goal": gl_plain,
               "engram_derive": dv_plain,
               "engram_add_trust_signal": ts_plain, "engram_add_person": pn_plain,
               "engram_add_cornerstone": cs_plain,
               "engram_add_task": tk_goal,  # a goal: without one the body has no post-commit call
               "engram_report_feeling": fl_plain,
               "engram_add_lesson": ls_plain}
    # The observation op takes the owner's own payload and vector blocks, which this file's calls (the server's
    # tools, with their own arguments) cannot send; its post-commit part is measured in test_s43_observation_owner_5473.
    assert set(creates) | {"engram_add_observation"} == set(tool_writes().CREATE_WRITES), (
        "a creating tool has no payload to measure it with")
    seen, current = set(), [None]
    for name in ("_write_json_cache_atomic", "_reset_principle_enactments"):
        real = getattr(env.core, name)

        def spy(*a, _real=real, **k):
            seen.add(current[0])
            return _real(*a, **k)

        monkeypatch.setattr(env.core, name, spy)
    for _, tool, payload in [(s.name, s.tool, s.payload) for s in SCENARIOS] + NOOPS:
        env.arm()
        env.set_flag(ABSENT)
        current[0] = tool
        env.call(tool, env.text(payload))
        current[0] = None
    for tool, payload in sorted(creates.items()):
        env.arm()
        env.set_flag(ABSENT)
        current[0] = tool
        reply = json.loads(env.call(tool, env.text(payload)))
        current[0] = None
        assert "error" not in reply, (tool, reply)
    seen.discard(None)
    assert seen, "the spy saw no post-commit part: it is not measuring"
    assert set(tool_writes().POST_COMMIT_TOOLS) == seen
