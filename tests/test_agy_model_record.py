"""Tests for the Antigravity model record (#3074): the PostToolUse hook that
appends one line per newly created node, and the read-only report over it.

THE RULE under test: a point no run has measured ends in UNKNOWN or NO RECORD,
never in a model name.

The F-numbers in the test names map each test to one item of the test list the
hook was written against. Item 10 (the build) is in
test_build_antigravity_target.py.

Every hook run here is a real subprocess on a temporary ENGRAM_HOME, unless a
test says it loads the module in process.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools.engine import build as engine

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
HOOK = SRC / "hooks" / "antigravity" / "engram-agy-model-record.py"
REPORT = SRC / "tools" / "engram-model-record-report.py"
WRITE_TOOLS = SRC / "model_gate_write_tools.json"

MAPPED = "claude-opus-4-8"
UNMAPPED = "a-model-no-table-knows"
BATCH = "engram_add_observation_batch"
OBS = "engram_add_observation"

FIELDS = [
    "v", "node_id", "call_id", "harness", "model_id", "model_source", "lineage",
    "self_lineage", "status", "reason", "gate_verdict", "gate_reason", "call_at",
    "recorded_at", "conversation_id", "root_conversation_id", "tool",
]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _env(home, extra=None):
    env = dict(os.environ)
    env.pop("CLAUDE_PLUGIN_ROOT", None)
    env["ENGRAM_HOME"] = str(home)
    env.update(extra or {})
    return env


def _payload(tool=OBS, result="__default__", model=MAPPED, form="lazy", server="engram",
             call_id="call-1", conversation="conv-1", root="conv-1", **top):
    if form == "lazy":
        call = {"id": call_id, "name": "call_mcp_tool",
                "args": {"ServerName": server, "ToolName": tool, "Arguments": {}}}
    else:
        call = {"id": call_id, "name": f"mcp_{server}_{tool}", "args": {}}
    data = {"toolCall": call, "modelName": model, "conversationId": conversation,
            "rootConversationId": root, "hookEventName": "PostToolUse", "error": ""}
    if result == "__default__":
        result = json.dumps({"observation_id": "ob_7001"})
    if result is not None:
        data["result"] = result
    if model is None:
        del data["modelName"]
    data.update(top)
    return data


def _run(payload, home, hook=HOOK, extra_env=None, cwd=None):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    proc = subprocess.run(
        [sys.executable, "-B", str(hook)], input=raw, capture_output=True,
        env=_env(home, extra_env), cwd=cwd, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == b"{}", proc.stdout
    return proc


def _record_file(home) -> Path:
    return Path(home) / "model-record" / "agy.jsonl"


def _text(home) -> str:
    path = _record_file(home)
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _records(home) -> list:
    return [json.loads(line) for line in _text(home).split("\n") if line.strip()]


def _record(payload, home, **kw) -> dict:
    before = len(_records(home))
    _run(payload, home, **kw)
    after = _records(home)
    assert len(after) == before + 1, after
    return after[-1]


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


def _load_hook(monkeypatch):
    """The hook module, in process, with sys.path restored after the test."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("agy_model_record_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_tree(tmp_path, core_source):
    """A bundle-shaped tree holding the hook and a stand-in engram_core."""
    root = tmp_path / "tree"
    (root / "hooks").mkdir(parents=True)
    shutil.copy(HOOK, root / "hooks" / HOOK.name)
    for name in ("_hooklib.py", "_model_gatelib.py"):
        shutil.copy(SRC / "hooks" / "claude" / name, root / "hooks" / name)
    shutil.copy(SRC / "engram_regular_io.py", root / "engram_regular_io.py")
    (root / "engram_core.py").write_text(core_source)
    return root / "hooks" / HOOK.name


# -- report helpers ---------------------------------------------------------


def _graph(home, nodes):
    """A minimal store: (id, type, created_at) rows."""
    db = Path(home) / "knowledge.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, created_at TEXT)")
    conn.executemany("INSERT INTO nodes VALUES (?, ?, ?)", nodes)
    conn.commit()
    conn.close()
    return db


def _at(second):
    return f"2026-01-01T00:00:{second:02d}+00:00"


def _line(node_id, second=10, **over):
    line = {
        "v": 1, "node_id": node_id, "call_id": "c", "harness": "antigravity",
        "model_id": MAPPED, "model_source": "hook_payload", "lineage": "anthropic:opus",
        "self_lineage": "anthropic:opus", "status": "ok", "reason": None,
        "gate_verdict": "no_gate", "gate_reason": None, "call_at": None,
        "recorded_at": _at(second), "conversation_id": "conv-secret",
        "root_conversation_id": "conv-secret", "tool": OBS,
    }
    line.update(over)
    return line


def _unknown(node_id, reason, **over):
    over.setdefault("lineage", None)
    return _line(node_id, status="unknown", reason=reason, **over)


def _null(reason, second=10):
    return _unknown(None, reason, second=second)


def _write_lines(home, lines, tail=""):
    path = _record_file(home)
    path.parent.mkdir(exist_ok=True)
    body = "".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines)
    path.write_text(body + tail)


def _report(home, *args, script=REPORT, code=0):
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--home", str(home), *args],
        capture_output=True, text=True, env=_env(home), timeout=60,
    )
    assert proc.returncode == code, (proc.returncode, proc.stdout, proc.stderr)
    return proc.stdout


def _report_json(home, *args):
    return json.loads(_report(home, "--json", *args))


# ---------------------------------------------------------------------------
# F1: the table is true
# ---------------------------------------------------------------------------

# Runs every creating tool for real on the graph under ENGRAM_HOME and prints one
# JSON list of {label, tool, raw, new, forced}.
_DRIVER = r'''
import io, json, os, sqlite3, sys, contextlib
home = os.environ["ENGRAM_HOME"]
sys.path.insert(0, sys.argv[1])
with contextlib.redirect_stdout(io.StringIO()):
    import server, engram_core
db = str(engram_core.DB_PATH)
assert db.startswith(home), "refusing to write outside the temporary home"
calls = []

def rows():
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        out = dict(conn.execute("select id, type from nodes"))
        conn.close()
        return out
    except sqlite3.OperationalError:
        return {}

def go(tool, params, label="", forced=None):
    fn = getattr(server, tool)
    fn = getattr(fn, "fn", fn)
    before = rows()
    with contextlib.redirect_stdout(io.StringIO()):
        raw = fn(json.dumps(params))
    after = rows()
    new = sorted(k for k in after if k not in before and after[k] != "evidence")
    calls.append({"label": tool + label, "tool": tool, "raw": raw, "new": new, "forced": forced})
    return json.loads(raw)

def obs(i, **kw):
    return dict(url="https://example.org/a", title="A page",
                quoted_text="The measured value was number %d in this run." % i,
                interpretation="It says the value.",
                claim="Distinct claim number %d about topic %s." % (i, "abcdefghij"[i % 10] * 9),
                quote_type="hard_data", **kw)

def item(i, **kw):
    return {k: v for k, v in obs(i, **kw).items() if k not in ("url", "title")}

o1 = go("engram_add_observation", obs(1))
o2 = go("engram_add_observation", obs(2), " evidence reused")
go("engram_add_observation", obs(3, is_predictive=True, predicted_event="It rains on the moon"), " new prediction")
go("engram_add_observation", obs(4, is_predictive=True, predicted_event="It rains on the moon"), " linked prediction")
bad = item(6)
bad["quote_type"] = "nonsense"
go("engram_add_observation_batch", dict(url="https://example.org/b", title="B", observations_json=json.dumps(
    [item(5), bad, item(7, is_predictive=True, predicted_event="Second event")])), " one bad item")
A, B = o1["observation_id"], o2["observation_id"]
go("engram_derive", dict(claim="Both runs gave a value.", supporting_ids=[A, B],
    logical_chain="Run 1 gave one and run 2 gave one, so both did.", reasoning_type="deductive_modus_ponens"))
go("engram_add_axiom", dict(claim="Measure before you claim.", basis="chosen"))
go("engram_add_conjecture", dict(claim="Rain is likely next week.", basis="clouds"))
go("engram_add_definition", dict(term="run", definition="One execution of the harness."))
go("engram_add_definition", dict(term="run", definition="One execution of the harness."), " same again")
g1 = go("engram_add_goal", dict(claim="Ship the thing quickly", motivation="speed matters"))
g2 = go("engram_add_goal", dict(claim="Test everything slowly", motivation="care matters"))
go("engram_goal_tension", dict(goal_id_a=g1.get("goal_id"), goal_id_b=g2.get("goal_id"),
    description="fast against slow", analysis="both cannot be had"))
go("engram_add_lesson", dict(claim="Check the unit before comparing values.", incident_ids=A,
    scaffolding_nudge="Look at the unit first.", logical_chain="The value had no unit, so check it.",
    reasoning_type="inductive_generalization", situation_pattern="compare values"))
c = go("engram_add_cornerstone", dict(tag="care", title="Care first", new_frame="I check first.",
    prior_frame="I guessed.", triggering_experience="A wrong value.", supporting_ids=[A]))
go("engram_outgrow_cornerstone", dict(old_cornerstone_id=c.get("cornerstone_id"), new_new_frame="I check twice.",
    new_triggering_experience="Again a wrong value.", new_supporting_ids=[B], new_title="Care twice"))
pn = go("engram_add_person", dict(name="Test Person", relation="colleague"))
go("engram_add_person", dict(name="Test Person", relation="colleague"), " same again")
go("engram_add_task", dict(description="Write the report", goal_id=g1.get("goal_id"), scope="milestone"))
go("engram_add_trust_signal", dict(subject_pn=pn.get("person_id"), source_obs_id=A, kind="honesty",
    polarity=1, weight=0.5, claim="They were honest."))
go("engram_ask", dict(question="What is the unit?", context_ids=[A]))
go("engram_contradict", dict(node_id_a=A, node_id_b=B, description="They differ.", root_cause="unit"))
go("engram_report_feeling", dict(reported_state="calm", trigger="a clean run"))
go("engram_ask", dict(question="x", context_ids=["ob_9999"]), " bad context")
real = engram_core.verify_write_durability
n = 0
for verdict in (engram_core.DURABILITY_NOT_DURABLE, engram_core.DURABILITY_INDETERMINATE):
    engram_core.verify_write_durability = lambda *a, v=verdict, **k: (v, {"forced": True})
    go("engram_add_conjecture", dict(claim="Forced conjecture " + verdict, basis="b"),
       " forced " + verdict, verdict)
    n += 1
    # an evidence node that exists, so the forced verdict falls on the observation and not on its evidence
    go("engram_add_observation_batch", dict(url="https://example.org/a", title="A page",
        observations_json=json.dumps([item(12 + n)])), " forced item " + verdict, verdict)
engram_core.verify_write_durability = real
sys.stdout.write("\n@@CALLS@@" + json.dumps(calls))
'''


def test_f1_recorded_ids_are_the_new_rows(tmp_path, monkeypatch):
    graph_home = tmp_path / "graph"
    record_home = tmp_path / "record"
    fake_user = tmp_path / "user"
    for d in (graph_home, record_home, fake_user):
        d.mkdir()
    cache = os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface")
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER, str(SRC)], capture_output=True, text=True, timeout=600,
        env=_env(graph_home, {"HOME": str(fake_user), "HF_HOME": cache, "HF_HUB_OFFLINE": "1"}),
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    calls = json.loads(proc.stdout.split("@@CALLS@@")[1])
    assert {c["tool"] for c in calls} == set(_load_hook(monkeypatch).CREATES)

    seen = 0
    for call in calls:
        _run(_payload(tool=call["tool"], result=call["raw"]), record_home)
        lines = _records(record_home)
        added, seen = lines[seen:], len(lines)
        recorded = sorted(x["node_id"] for x in added if x["node_id"] is not None)
        if call["forced"] == "not_durable":
            assert call["new"], (call["label"], call["raw"])  # the row is there; the read-back said no
            assert recorded == [], call["label"]
            assert [x["reason"] for x in added] == ["call_errored"], call["label"]
        else:
            assert recorded == call["new"], call["label"]

    by_label = {c["label"]: c for c in calls}
    # the cases the comparison is meant to include did happen
    assert len(by_label[OBS + " new prediction"]["new"]) == 2
    assert len(by_label[OBS + " linked prediction"]["new"]) == 1
    assert len(by_label[OBS + " evidence reused"]["new"]) == 1
    assert len(by_label[BATCH + " one bad item"]["new"]) == 3
    assert by_label[BATCH + " forced item indeterminate"]["new"]
    assert '"failed_not_durable"' in by_label[BATCH + " forced item not_durable"]["raw"]
    assert '"durability_indeterminate"' in by_label[BATCH + " forced item indeterminate"]["raw"]


# ---------------------------------------------------------------------------
# F2: the table is complete
# ---------------------------------------------------------------------------


def test_f2_creates_and_not_creating_cover_every_write_tool(monkeypatch):
    """Every write tool of the generated list is in exactly one of the hook's two
    lists, so a new write tool turns this red.  It cannot see a creating tool
    that someone puts into NOT_CREATING by mistake: its nodes would read NO
    RECORD."""
    hook = _load_hook(monkeypatch)
    writes = set(json.loads(WRITE_TOOLS.read_text())["write_tools"])
    assert not set(hook.CREATES) & set(hook.NOT_CREATING)
    assert set(hook.CREATES) | set(hook.NOT_CREATING) == writes


# ---------------------------------------------------------------------------
# F3: the tool name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("form, server", [
    ("lazy", "engram"), ("eager", "engram"), ("eager", "my_own_memory_server"),
])
def test_f3_every_call_form_records(home, form, server):
    line = _record(_payload(form=form, server=server), home)
    assert (line["node_id"], line["tool"]) == ("ob_7001", OBS)


@pytest.mark.parametrize("payload", [
    _payload(tool="engram_query"),
    _payload(tool="engram_retract"),
    _payload(tool="xengram_add_observation"),
    _payload(tool="create_issue", server="github"),
    _payload(tool="create_issue", server="github", form="eager"),
    _payload(tool=OBS + "\n"),
    _payload(tool=OBS + "\n", form="eager"),
], ids=["query", "non-creating", "no-anchor", "other-lazy", "other-eager", "newline-lazy", "newline-eager"])
def test_f3_other_names_give_no_line(home, payload):
    assert _run(payload, home).stderr == b""
    assert not _record_file(home).exists()


@pytest.mark.parametrize("bad", ["ob_7001\n", "OB_7001", "ob_", "ob_1234567890123", "ob_7001x", 7001])
def test_f3_unreadable_id_is_not_accepted(home, bad):
    line = _record(_payload(result=json.dumps({"observation_id": bad})), home)
    assert (line["node_id"], line["reason"], line["status"]) == (None, "result_unparsed", "unknown")


# ---------------------------------------------------------------------------
# F4: only the new id
# ---------------------------------------------------------------------------


def test_f4_listed_old_nodes_are_not_recorded(home):
    result = json.dumps({
        "observation_id": "ob_7009",
        "similar_nodes": [{"id": "ob_7001"}, {"id": "dv_7002"}],
        "note": "looks like ob_7003",
    })
    _run(_payload(result=result), home)
    assert [x["node_id"] for x in _records(home)] == ["ob_7009"]


@pytest.mark.parametrize("status, expected", [("created", ["ob_7001", "pr_7001"]),
                                              ("linked_to_existing", ["ob_7001"]),
                                              (None, ["ob_7001"])])
def test_f4_prediction_only_when_created(home, status, expected):
    result = {"observation_id": "ob_7001", "prediction_id": "pr_7001"}
    if status:
        result["prediction_status"] = status
    _run(_payload(result=json.dumps(result)), home)
    assert [x["node_id"] for x in _records(home)] == expected


# ---------------------------------------------------------------------------
# F5: {} and exit 0 on every path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [
    b"not json MARKER", b"", b"[1, 2]", b'"MARKER"', b"{}", b'{"toolCall": 3}',
    b'{"toolCall": {"name": 5}}', b'{"toolCall": {"name": "call_mcp_tool"}}',
    b'{"toolCall": {"name": "call_mcp_tool", "args": {"ToolName": 4}}}',
    b"\xff\xfe", b"[" * 100000,
], ids=["bad", "empty", "list", "string", "no-toolcall", "toolcall-int", "name-int",
        "no-args", "toolname-int", "bytes", "deep"])
def test_f5_bad_input(home, raw):
    proc = _run(raw, home)
    assert not _record_file(home).exists()
    assert b"MARKER" not in proc.stderr


def test_f5_over_the_cap(home):
    payload = _payload(lastUserInput="x" * (8 * 1024 * 1024))
    _run(payload, home)
    assert not _record_file(home).exists()


def test_f5_over_the_cap_is_read_to_the_end(home):
    proc = subprocess.Popen([sys.executable, "-B", str(HOOK)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, env=_env(home))
    chunk = b" " * (1024 * 1024)
    for _ in range(24):
        proc.stdin.write(chunk)  # BrokenPipeError here when the hook stops reading
        proc.stdin.flush()
    out, _ = proc.communicate(timeout=60)
    assert (proc.returncode, out.strip()) == (0, b"{}")


def test_f5_over_the_cap_is_read_in_pieces(home, monkeypatch):
    hook = _load_hook(monkeypatch)
    sizes, left = [], [b"x", b"x", b""]

    class Stdin:
        class buffer:  # noqa: N801 - the name the hook uses
            @staticmethod
            def read(size=-1):
                sizes.append(size)
                return left.pop(0)

    monkeypatch.setattr(sys, "stdin", Stdin)
    hook.record(b" " * (hook.STDIN_MAX_BYTES + 1))
    assert len(sizes) == 3 and all(0 < size <= hook.STDIN_MAX_BYTES for size in sizes)


def test_f5_a_long_odd_name_takes_no_time(home, monkeypatch):
    hook = _load_hook(monkeypatch)
    began = time.monotonic()
    assert hook.tool_of(_payload(tool="engram_" * 32000 + "!", form="eager")) is None
    assert time.monotonic() - began < 2


def test_f5_an_import_that_prints_adds_nothing_to_the_answer(tmp_path, home):
    hook = _fake_tree(tmp_path, "print('NOISE')\ndef model_id_to_lineage(m):\n    print('NOISE')\n    return 'a:b'\n")
    assert _record(_payload(), home, hook=hook)["lineage"] == "a:b"  # _run checks stdout


def test_f5_just_under_the_cap_is_read(home):
    payload = _payload(lastUserInput="x" * (8 * 1024 * 1024 - 2000))
    assert _record(payload, home)["node_id"] == "ob_7001"


@pytest.mark.parametrize("over, read", [(0, True), (1, False)], ids=["at-the-cap", "one-over"])
def test_f5_the_cap_is_exact(home, over, read):
    raw = json.dumps(_payload()).encode()
    _run(raw + b" " * (8 * 1024 * 1024 + over - len(raw)), home)
    assert _record_file(home).exists() is read


def _assert_refused(proc):
    lines = proc.stderr.decode().strip().split("\n")
    assert len(lines) == 1 and lines[0], lines
    assert "MARKER" not in lines[0]
    assert "ob_7001" not in lines[0]


def _marked():
    return _payload(lastUserInput="MARKER")


def test_f5_unwritable_home(home):
    if os.geteuid() == 0:
        pytest.skip("root ignores the mode bits")
    home.chmod(0o500)
    try:
        _assert_refused(_run(_marked(), home))
        assert not (home / "model-record").exists()
    finally:
        home.chmod(0o700)


def test_f5_relative_engram_home(tmp_path):
    (tmp_path / "rel").mkdir()
    proc = _run(_marked(), "rel", cwd=tmp_path)
    assert os.listdir(tmp_path / "rel") == []
    assert b"MARKER" not in proc.stderr


def test_f5_missing_home_is_not_created(tmp_path):
    missing = tmp_path / "nowhere"
    _assert_refused(_run(_marked(), missing))
    assert not missing.exists()


@pytest.mark.parametrize("broken", ["_hooklib.py", "engram_regular_io.py"])
def test_f5_broken_import(tmp_path, home, broken):
    hook = _fake_tree(tmp_path, "def model_id_to_lineage(m):\n    return ''\n")
    target = hook.parent / broken if broken.startswith("_") else hook.parent.parent / broken
    target.write_text("raise ImportError('MARKER-in-import')\n")
    proc = _run(_marked(), home, hook=hook)
    assert not _record_file(home).exists()
    _assert_refused(proc)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_f5_odd_file_in_place_of_the_record(tmp_path, home, kind):
    (home / "model-record").mkdir(mode=0o700)
    target = tmp_path / "target"
    target.write_text("untouched")
    target.chmod(0o644)
    path = _record_file(home)
    if kind == "symlink":
        path.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, path)
    else:
        os.mkfifo(path)
    # _run has its own 60 s limit; a FIFO that blocked would hit it
    _assert_refused(_run(_marked(), home))
    assert target.read_text() == "untouched"
    assert target.stat().st_mode & 0o777 == 0o644


def test_f5_symlink_in_place_of_the_folder(tmp_path, home):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    (home / "model-record").symlink_to(elsewhere)
    _assert_refused(_run(_marked(), home))
    assert os.listdir(elsewhere) == []
    assert elsewhere.stat().st_mode & 0o777 == 0o755


def test_f5_folder_of_another_user(home, monkeypatch):
    hook = _load_hook(monkeypatch)
    monkeypatch.syspath_prepend(str(SRC))
    (home / "model-record").mkdir()
    monkeypatch.setattr(hook.os, "getuid", lambda: os.geteuid() + 1)
    with pytest.raises(hook._Refused):
        hook._write(str(home), [{"v": 1}])
    assert os.listdir(home / "model-record") == []


# ---------------------------------------------------------------------------
# F6: one test per point no run has measured
# ---------------------------------------------------------------------------


def _assert_no_id(line, reason):
    assert line["node_id"] is None
    assert line["reason"] == reason
    assert line["status"] == "unknown"


@pytest.mark.parametrize("result", [None, "", 7, {"observation_id": "ob_7001"}],
                         ids=["absent", "empty", "number", "object"])
def test_f6_no_result(home, result):
    _assert_no_id(_record(_payload(result=result), home), "result_missing")


def test_f6_cut_result_that_still_shows_an_id(home):
    cut = '{"observation_id": "ob_7001", "claim": "the rest was cu'
    _assert_no_id(_record(_payload(result=cut), home), "result_unparsed")


@pytest.mark.parametrize("result", [
    'Result: {"observation_id": "ob_7001"}', '{"observation_id": "ob_7001"}\nwarning: x',
    '["ob_7001"]', '{"other": "ob_7001"}',
], ids=["prefix", "suffix", "list", "wrong-key"])
def test_f6_text_around_or_instead_of_the_json(home, result):
    _assert_no_id(_record(_payload(result=result), home), "result_unparsed")


@pytest.mark.parametrize("over", [
    {"error": "boom", "result": None},
    {"result": json.dumps({"error": "refused"})},
    {"error": "boom", "result": "not json"},
], ids=["harness-error", "tool-error", "error-and-garbage"])
def test_f6_errored_call(home, over):
    payload = _payload()
    payload.update(over)
    if payload["result"] is None:
        del payload["result"]
    _assert_no_id(_record(payload, home), "call_errored")


def test_f6_batch_item_errors(home):
    result = json.dumps({"results": [
        {"observation_id": "ob_7001"},
        {"error": "bad item", "observation_id": "ob_7002"},
        {"status": "durability_indeterminate", "observation_id": "ob_7003", "error": "maybe"},
        {"status": "failed_not_durable", "observation_id": "ob_7004", "error": "gone"},
    ]})
    _run(_payload(tool=BATCH, result=result), home)
    lines = _records(home)
    assert [x["node_id"] for x in lines] == ["ob_7001", "ob_7003", None]
    assert lines[-1]["reason"] == "call_errored"


def test_f6_batch_goes_on_after_an_odd_item(home):
    result = json.dumps({"results": [3, None, {"observation_id": "ob_7001"}]})
    assert _record(_payload(tool=BATCH, result=result), home)["node_id"] == "ob_7001"


def test_f6_unmapped_name(home):
    line = _record(_payload(model=UNMAPPED), home)
    assert (line["model_id"], line["lineage"], line["status"], line["reason"]) == (
        UNMAPPED, None, "unknown", "model_not_mapped")


@pytest.mark.parametrize("model", [None, ""], ids=["absent", "empty"])
def test_f6_no_name_is_not_filled_from_an_earlier_line(home, model):
    _record(_payload(), home)
    line = _record(_payload(model=model, call_id="call-2"), home)
    assert (line["model_id"], line["lineage"], line["model_source"], line["reason"]) == (
        None, None, "none", "model_not_given")


@pytest.mark.parametrize("model", ["x" * 201, "claude-opus-4-8\n", "a\x00b", "a\x85b", 4, ["claude-opus-4-8"]],
                         ids=["long", "newline", "nul", "c1", "int", "list"])
def test_f6_unusable_name(home, model):
    line = _record(_payload(model=model), home)
    assert (line["model_id"], line["lineage"], line["model_source"], line["reason"]) == (
        None, None, "none", "model_invalid")


def test_f6_a_name_of_200_is_kept(home):
    line = _record(_payload(model="x" * 200), home)
    assert (line["model_id"], line["reason"]) == ("x" * 200, "model_not_mapped")


def test_f6_result_reason_wins_over_model_reason(home):
    _assert_no_id(_record(_payload(result=None, model=None), home), "result_missing")


def test_f6_call_that_never_reached_the_hook_is_no_record(home):
    _graph(home, [("ob_7001", "observation", _at(1)), ("ob_7002", "observation", _at(30))])
    _write_lines(home, [_line("ob_7001", conversation_id="root", root_conversation_id="root")])
    out = _report_json(home)
    assert out["matches"] == ["ob_7001"]
    assert out["no_record"] == ["ob_7002"]
    assert out["unknown"] == {}


# ---------------------------------------------------------------------------
# F7: injection and content
# ---------------------------------------------------------------------------


def test_f7_line_breaks_add_no_line(home):
    fake = "\n" + json.dumps(_line("ob_7999")) + "\n"
    payload = _payload(
        result=json.dumps({"observation_id": "ob_7001", "claim": fake}), model="m" + fake[:100])
    payload["toolCall"]["args"]["Arguments"] = {"claim": fake}
    payload["toolCall"]["id"] = "id" + fake[:50]
    _run(payload, home)
    text = _text(home)
    assert text.count("\n") == 1
    assert "ob_7999" not in text


def test_f7_separator_characters_stay_on_one_line(home):
    _run(_payload(model="a\u2028b"), home)
    assert len(_text(home).splitlines()) == 1


def test_f7_no_content_reaches_the_file(home, tmp_path):
    payload = _payload(
        result=json.dumps({"observation_id": "ob_7001", "claim": "SECRET-result"}),
        lastUserInput="SECRET-user", cwd="/SECRET/cwd", transcriptPath="/SECRET/transcript")
    payload["toolCall"]["args"]["Arguments"] = {"claim": "SECRET-args"}
    payload["toolCall"]["args"]["ServerName"] = "SECRET-server"
    _run(payload, home, extra_env={"SOME_VALUE": "SECRET-env"})
    assert "SECRET" not in _text(home)
    assert str(home) not in _text(home)


# ---------------------------------------------------------------------------
# F8: the file
# ---------------------------------------------------------------------------


def _mode(path):
    return os.stat(path).st_mode & 0o777


@pytest.mark.parametrize("existing", [False, True], ids=["new", "already-there"])
def test_f8_modes(home, existing):
    if existing:
        (home / "model-record").mkdir()
        (home / "model-record").chmod(0o755)
        _record_file(home).write_text("")
        _record_file(home).chmod(0o644)
    old = os.umask(0)
    try:
        _record(_payload(), home)
    finally:
        os.umask(old)
    assert _mode(home / "model-record") == 0o700
    assert _mode(_record_file(home)) == 0o600


def test_f8_mode_is_tightened_on_every_call(home):
    _record(_payload(), home)
    _record_file(home).chmod(0o666)
    _record(_payload(), home)
    assert _mode(_record_file(home)) == 0o600


def test_f8_twenty_processes(home):
    procs = [subprocess.Popen([sys.executable, "-B", str(HOOK)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(home))
             for _ in range(20)]
    for i, proc in enumerate(procs):
        proc.stdin.write(json.dumps(_payload(call_id=f"call-{i}")).encode())
    for proc in procs:
        proc.stdin.close()
    for proc in procs:
        assert proc.wait(timeout=60) == 0
        assert proc.stdout.read().strip() == b"{}"
        assert proc.stderr.read() == b""
        proc.stdout.close()
        proc.stderr.close()
    assert sorted(x["call_id"] for x in _records(home)) == sorted(f"call-{i}" for i in range(20))


def test_f8_a_batch_is_one_append(home, monkeypatch):
    hook = _load_hook(monkeypatch)
    monkeypatch.syspath_prepend(str(SRC))
    import engram_regular_io

    calls = []
    real = engram_regular_io.append_regular_line
    monkeypatch.setattr(engram_regular_io, "append_regular_line",
                        lambda path, text: (calls.append(text), real(path, text))[1])
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    result = json.dumps({"results": [{"observation_id": f"ob_70{i:02d}"} for i in range(5)]})
    hook.record(json.dumps(_payload(tool=BATCH, result=result)).encode())
    assert len(calls) == 1
    assert [x["node_id"] for x in _records(home)] == [f"ob_70{i:02d}" for i in range(5)]
    assert {x["call_id"] for x in _records(home)} == {"call-1"}


def test_f8_half_line_does_not_swallow_the_next(home):
    (home / "model-record").mkdir()
    _record_file(home).write_text('{"v": 1, "node_id": "ob_7')
    _run(_payload(), home)
    lines = _text(home).split("\n")
    assert len(lines) == 3 and lines[2] == ""
    assert json.loads(lines[1])["node_id"] == "ob_7001"


def test_f8_first_record_is_line_one(home):
    _run(_payload(), home)
    lines = _text(home).split("\n")
    assert len(lines) == 2 and lines[1] == ""
    assert json.loads(lines[0])["node_id"] == "ob_7001"


def test_f8_records_follow_each_other_without_a_blank_line(home):
    for _ in range(3):
        _run(_payload(), home)
    lines = _text(home).split("\n")
    assert len(lines) == 4 and lines[3] == "" and all(lines[:3])


# ---------------------------------------------------------------------------
# F8a: the fields
# ---------------------------------------------------------------------------


def test_f8a_field_order_and_values(home):
    line = _record(_payload(root="root-1"), home)
    assert list(line) == FIELDS
    assert line.pop("recorded_at").endswith("+00:00")
    assert line == {
        "v": 1, "node_id": "ob_7001", "call_id": "call-1", "harness": "antigravity",
        "model_id": MAPPED, "model_source": "hook_payload", "lineage": "anthropic:opus",
        "self_lineage": None, "status": "ok", "reason": None, "gate_verdict": "no_gate",
        "gate_reason": None, "call_at": None, "conversation_id": "conv-1",
        "root_conversation_id": "root-1", "tool": OBS,
    }


@pytest.mark.parametrize("bad", ["x" * 201, "a\nb", 5, None], ids=["long", "control", "int", "null"])
def test_f8a_unusable_payload_ids(home, bad):
    line = _record(_payload(call_id=bad, conversation=bad, root=bad), home)
    assert (line["call_id"], line["conversation_id"], line["root_conversation_id"]) == (None, None, None)
    assert line["node_id"] == "ob_7001"


def test_f8a_payload_id_of_200_is_kept(home):
    assert _record(_payload(call_id="x" * 200), home)["call_id"] == "x" * 200


def test_f8a_name_of_spaces_is_kept(home):
    line = _record(_payload(model="   "), home)
    assert (line["model_id"], line["model_source"], line["reason"]) == (
        "   ", "hook_payload", "model_not_mapped")


@pytest.mark.parametrize("config, expected", [
    (None, None), ("{", None), ('{"self_lineage": "Not A Lineage"}', None),
    ('{"self_lineage": ""}', None), ('{"self_lineage": "anthropic:opus"}', "anthropic:opus"),
], ids=["dormant", "unreadable", "malformed", "blank", "ok"])
def test_f8a_self_lineage(home, config, expected):
    if config is not None:
        (home / "config.json").write_text(config)
    assert _record(_payload(), home)["self_lineage"] == expected


@pytest.mark.parametrize("core_source", [
    "def model_id_to_lineage(m):\n    raise RuntimeError('boom')\n",
    "raise ImportError('boom')\n",
    "",
], ids=["raises", "cannot-import", "no-function"])
def test_f8a_mapper_unavailable(tmp_path, home, core_source):
    hook = _fake_tree(tmp_path, core_source)
    line = _record(_payload(), home, hook=hook)
    assert (line["node_id"], line["model_id"], line["lineage"], line["reason"], line["status"]) == (
        "ob_7001", MAPPED, None, "mapper_unavailable", "unknown")


def test_f8a_mapper_that_answers_empty_is_not_mapped(tmp_path, home):
    hook = _fake_tree(tmp_path, "def model_id_to_lineage(m):\n    return ''\n")
    assert _record(_payload(), home, hook=hook)["reason"] == "model_not_mapped"


def test_f8a_closed_lists(home):
    _graph(home, [(f"ob_70{i:02d}", "observation", _at(30)) for i in range(1, 8)])
    _write_lines(home, [
        _unknown("ob_7001", "mapper_unavailable"),
        _unknown("ob_7002", "a_new_reason"),
        _line("ob_7003", gate_verdict="passed"),
        _line("ob_7004", harness="other"),
        _line("ob_7005", model_source="guess"),
        _line("ob_7006", status="fine"),
        _line("ob_7007", gate_reason="made_up"),
    ])
    out = _report_json(home)
    assert out["unknown"] == {"mapper_unavailable": ["ob_7001"]}
    assert out["unreadable_rows"] == 6
    assert out["no_record"] == [f"ob_70{i:02d}" for i in range(2, 8)]


# ---------------------------------------------------------------------------
# F8b: the built bundle
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    out = tmp_path_factory.mktemp("agy-record") / "bundle"
    engine.build_plugin(repo_root=str(REPO_ROOT), plugin_root=str(out), tier="essential",
                        target="antigravity")
    return out


def test_f8b_hook_and_report_run_from_the_bundle(bundle, home):
    hook = bundle / "hooks" / HOOK.name
    assert "CLAUDE_PLUGIN_ROOT" not in _env(home)
    line = _record(_payload(), home, hook=hook, cwd=bundle)
    assert (line["node_id"], line["lineage"]) == ("ob_7001", "anthropic:opus")
    _graph(home, [("ob_7001", "observation", _at(1))])
    out = _report(home, script=bundle / "tools" / REPORT.name)
    assert "Nodes compared: 1" in out


# ---------------------------------------------------------------------------
# F9: the report
# ---------------------------------------------------------------------------

NOT_COVERED = ("Changes to existing nodes are not covered (for example engram_requote, "
               "engram_update_task).")
FOOTER = "Built from the vendor's documentation. No run in Antigravity has checked it."
SHORT = "no line names this node"
LONG = "calls were seen whose node could not be read; this may be one of them"


def test_f9_unread_call_beside_no_record(home):
    _graph(home, [("ob_7001", "observation", _at(1)), ("ob_7002", "observation", _at(20))])
    _write_lines(home, [_line("ob_7001"), _null("result_unparsed", 21)])
    out = _report(home)
    assert "Calls whose node could not be read: 1\n  result_unparsed: 1\n" in out
    assert out.index("could not be read") < out.index("Model axis")
    assert f"NO RECORD: 1 ({SHORT}; 1 {LONG})\n    ob_7002\n" in out


def test_f9_short_wording_without_unread_calls(home):
    _graph(home, [("ob_7001", "observation", _at(1)), ("ob_7002", "observation", _at(20))])
    _write_lines(home, [_line("ob_7001")])
    out = _report(home)
    assert f"NO RECORD: 1 ({SHORT})\n    ob_7002\n" in out
    assert LONG not in out
    assert "Calls whose node could not be read: 0" in out


def test_f9_first_recorded_node_is_compared_and_old_ones_are_not(home):
    _graph(home, [("ob_7000", "observation", _at(1)), ("ob_7001", "observation", _at(9))])
    _write_lines(home, [_line("ob_7001", second=10)])
    out = _report_json(home)
    assert out["matches"] == ["ob_7001"]
    assert out["no_record"] == []
    assert out["compared"] == 1


def test_f9_edges_of_both_windows_are_inside(home):
    _graph(home, [
        ("ob_7001", "observation", _at(1)), ("ob_7002", "observation", _at(9)),
        ("ob_7003", "observation", _at(10)),
    ])
    _write_lines(home, [_line("ob_7001", second=10)])
    assert _report_json(home)["no_record"] == ["ob_7003"]
    since = _report_json(home, "--since", _at(10))
    assert (since["matches"], since["no_record"]) == (["ob_7001"], ["ob_7003"])


@pytest.mark.parametrize("version", [2, True, "1", None])
def test_f9_a_line_of_another_version_is_not_read(home, version):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001", v=version)])
    out = _report_json(home)
    assert out["unreadable_rows"] == 1 and out["matches"] == []


def test_f9_lines_that_disagree_about_the_gate(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001"), _line("ob_7001", gate_verdict="verified")])
    out = _report_json(home)
    assert out["gate"] == {"conflicting records": 1} and out["matches"] == []


def test_f9_every_axis_value(home):
    _graph(home, [
        ("ob_7001", "observation", _at(11)), ("ob_7002", "observation", _at(11)),
        ("ob_7003", "observation", _at(11)), ("ob_7004", "observation", _at(11)),
        ("ob_7005", "observation", _at(11)), ("ob_7006", "observation", _at(11)),
        ("ob_7007", "observation", _at(11)),
        ("ev_7001", "evidence", _at(11)), ("pr_7001", "prediction", _at(11)),
    ])
    _write_lines(home, [
        _line("ob_7001"),
        _line("ob_7002", model_id="claude-fable-5-0", lineage="anthropic:fable"),
        _unknown("ob_7003", "model_not_mapped", model_id=UNMAPPED),
        _unknown("ob_7004", "mapper_unavailable"),
        _line("ob_7005", self_lineage=None),
        _unknown("ob_7006", "model_not_given", model_id=None, model_source="none"),
        _line("pr_7001"),
    ])
    out = _report_json(home)
    assert out["matches"] == ["ob_7001"]
    assert out["differs"] == [{"id": "ob_7002", "model": "claude-fable-5-0"}]
    assert out["unknown"] == {
        "model_not_mapped": ["ob_7003"],
        "mapper_unavailable": ["ob_7004"],
        "no self_lineage in the record": ["ob_7005"],
        "model_not_given": ["ob_7006"],
    }
    # ob_7004's name maps today: shown as recomputed, never as a match
    assert out["recomputed"] == [{"id": "ob_7004", "model": MAPPED, "lineage": "anthropic:opus"}]
    assert out["no_record"] == ["ob_7007"]
    assert out["gate"] == {"no_gate": 6}
    assert out["compared"] == 7
    text = _report(home)
    assert "DIFFERS (WARN): 1\n    ob_7002  claude-fable-5-0\n" in text
    assert "ob_7004 (recomputed: anthropic:opus)" in text
    assert "Evidence and prediction nodes are left out." in text
    assert NOT_COVERED in text and FOOTER in text
    assert "step back" in text
    assert "conv-secret" not in text
    assert "conv-secret" not in _report(home, "--json")


@pytest.mark.parametrize("model, own, verdict", [
    ("claude-opus-5-6-medium", "anthropic:opus", "unknown"),
    ("claude-opus-4-6-thinking", "anthropic:opus", "unknown"),
    ("claude-opus-5-6", "anthropic:opus-medium", "unknown"),
    ("claude-opus-5-6-high", "anthropic:opus-medium", "unknown"),
    ("claude-opus-5-6-medium", "anthropic:opus-medium", "matches"),
    ("claude-sonnet-5-6-medium", "anthropic:opus", "differs"),
    ("claude-sonnet-5-6-medium", "anthropic:opus-medium", "differs"),
    ("claude-opusx-5-6", "anthropic:opus", "differs"),
    ("claude-opus-5-6", "openai:opus", "differs"),
])
def test_f9_a_suffix_on_the_family_is_unknown(home, model, own, verdict):
    # The name goes through the real mapper, by way of the hook: a word after the version stays in the family.
    (home / "config.json").write_text(json.dumps({"self_lineage": own}), encoding="utf-8")
    row = _record(_payload(model=model), home)
    assert row["status"] == "ok" and row["self_lineage"] == own
    _graph(home, [(row["node_id"], "observation", row["recorded_at"])])
    out = _report_json(home)
    unknown = {"same family name, other suffix": [row["node_id"]]} if verdict == "unknown" else {}
    assert out["unknown"] == unknown
    assert out["matches"] == ([row["node_id"]] if verdict == "matches" else [])
    assert [d["id"] for d in out["differs"]] == ([row["node_id"]] if verdict == "differs" else [])


def test_f9_model_name_is_printed_through_the_gate_printer(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001", model_id="bad name!", lineage="anthropic:fable")])
    out = _report(home)
    assert "bad name!" not in out
    assert "sha256" in out


def test_f9_recomputed_name_is_printed_through_the_gate_printer(home):
    name = "claude-opus-4-" + "8" * 150  # maps to a family, and is too long to print
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_unknown("ob_7001", "mapper_unavailable", model_id=name)])
    (entry,) = _report_json(home)["recomputed"]
    assert entry["lineage"] == "anthropic:opus"
    assert name not in entry["model"] and "sha256" in entry["model"]


FIRST = "The first readable line is a call whose node could not be read. If that call made a node,"


@pytest.mark.parametrize("more", [False, True], ids=["alone", "before a named line"])
@pytest.mark.parametrize("reason", ["result_unparsed", "result_missing", "call_errored"])
def test_f9_a_first_line_without_a_node_is_said(home, reason, more):
    """If it made a node, that node is older than the line, so without --since no list can hold it."""
    _graph(home, [("ob_7001", "observation", _at(9))] + [("ob_7002", "observation", _at(19))] * more)
    _write_lines(home, [_null(reason, 10)] + [_line("ob_7002", second=20)] * more)
    assert _report_json(home)["no_record"] == [] and FIRST in _report(home)
    assert _report_json(home, "--since", _at(0))["no_record"] == ["ob_7001"]
    assert FIRST not in _report(home, "--since", _at(0))


def test_f9_a_later_line_without_a_node_is_not_said_to_be_first(home):
    _graph(home, [("ob_7001", "observation", _at(9))])
    _write_lines(home, [_line("ob_7001"), _null("result_unparsed", 20)])
    assert FIRST not in _report(home)


@pytest.mark.parametrize("second", [
    {"model_id": "claude-fable-5-0", "lineage": "anthropic:fable"},
    {"self_lineage": "anthropic:fable"},
    {"call_id": "another"},
    {"model_id": "claude-opus-4-9"},
], ids=["model", "self", "call", "model name only"])
def test_f9_conflicting_lines(home, second):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001"), _line("ob_7001", second=11, **second)])
    out = _report_json(home)
    assert out["unknown"] == {"conflicting records": ["ob_7001"]}
    assert out["matches"] == [] and out["differs"] == []


def test_f9_same_content_twice_is_one(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001"), _line("ob_7001", second=11)])
    out = _report_json(home)
    assert out["matches"] == ["ob_7001"]
    assert out["gate"] == {"no_gate": 1}


@pytest.mark.parametrize("over, why", [
    ({"model_id": None, "model_source": "none"}, "no model in the record"),
    ({"model_id": ""}, "no model in the record"),
    ({"reason": "model_not_given"}, "model_not_given"),
    ({"lineage": None}, "no lineage in the record"),
    ({"self_lineage": None}, "no self_lineage in the record"),
    ({"status": "unknown"}, "status is not ok"),
    ({"model_source": "none"}, "model_source is not hook_payload"),
    ({"model_source": "calling_row"}, "model_source is not hook_payload"),
    ({"harness": "codex"}, "harness is not antigravity"),
    ({"harness": "claude-code"}, "harness is not antigravity"),
    ({"gate_verdict": "verified"}, "gate_verdict is not no_gate"),
    ({"gate_verdict": "unverified"}, "gate_verdict is not no_gate"),
    ({"gate_verdict": "dormant"}, "gate_verdict is not no_gate"),
    ({"gate_verdict": "not_seen"}, "gate_verdict is not no_gate"),
], ids=["no model", "empty model", "a reason", "no lineage", "no self", "status", "source none",
        "source row", "harness", "harness claude-code", "gate verified", "gate unverified",
        "gate dormant", "gate not seen"])
def test_f9_a_line_that_contradicts_itself_is_unknown(home, over, why):
    """Of these the hook writes only "no self" (that setting unset); the others take a changed file."""
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001", **over)])
    out = _report_json(home)
    assert out["unknown"] == {why: ["ob_7001"]}
    assert out["matches"] == [] and out["differs"] == []


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable"])
def test_f9_no_record_file(home, state):
    _graph(home, [("ob_7001", "observation", _at(1))])
    if state != "missing":
        (home / "model-record").mkdir()
        if state == "empty":
            _record_file(home).write_text("")
        else:
            os.mkfifo(_record_file(home))
    out = _report(home)
    assert out.split("\n")[0] == f"The record file is {state}."
    assert _report_json(home)["record_file"] == state
    since = _report_json(home, "--since", _at(0))
    assert since["no_record"] == ["ob_7001"]


def test_f9_half_written_line(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001")], tail='{"v": 1, "node_')
    out = _report(home)
    assert out.split("\n")[0] == "Unreadable rows: 1"
    assert "matches: 1" in out


def test_f9_since(home):
    _graph(home, [
        ("ob_7001", "observation", _at(1)),   # old, recorded before
        ("ob_7002", "observation", _at(2)),   # old, recorded since
        ("ob_7003", "observation", _at(30)),  # new, never recorded
        ("ob_7004", "observation", _at(3)),   # old, never recorded
    ])
    _write_lines(home, [
        _line("ob_7001", second=5), _null("result_missing", 6),
        _line("ob_7002", second=25), _null("call_errored", 26),
    ])
    out = _report_json(home, "--since", "2026-01-01T00:00:20Z")
    assert out["matches"] == ["ob_7002"]
    assert out["no_record"] == ["ob_7003"]
    assert out["unread_calls"] == {"call_errored": 1}
    assert out["compared"] == 2


def test_f9_since_sees_a_conflict_with_an_older_line(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [
        _line("ob_7001", second=5, model_id="claude-fable-5-0", lineage="anthropic:fable"),
        _line("ob_7001", second=25),
    ])
    out = _report_json(home, "--since", _at(20))
    assert out["unknown"] == {"conflicting records": ["ob_7001"]}
    assert out["matches"] == []


def test_f9_a_node_with_an_unreadable_time_is_kept_in(home):
    _graph(home, [("ob_7001", "observation", "not a time"), ("ob_7002", "observation", None)])
    _write_lines(home, [_null("result_missing")])
    assert _report_json(home, "--since", _at(20))["no_record"] == ["ob_7001", "ob_7002"]
    assert _report_json(home)["no_record"] == ["ob_7001", "ob_7002"]


@pytest.mark.parametrize("zone", ["UTC+5", "UTC-5"])
def test_f9_a_since_without_a_zone_is_utc(home, monkeypatch, zone):
    monkeypatch.setenv("TZ", zone)
    _graph(home, [("ob_7001", "observation", _at(10)), ("ob_7002", "observation", _at(30))])
    assert _report_json(home, "--since", "2026-01-01T00:00:20")["no_record"] == ["ob_7002"]


def test_f9_a_symlink_in_place_of_the_record_is_not_followed(home, tmp_path):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001")])
    _record_file(home).rename(tmp_path / "elsewhere")
    _record_file(home).symlink_to(tmp_path / "elsewhere")
    out = _report_json(home)
    assert (out["record_file"], out["matches"]) == ("unreadable", [])


def test_f9_database_is_unchanged(home):
    db = _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001")])
    before = db.read_bytes()
    _report(home)
    assert db.read_bytes() == before


@pytest.mark.parametrize("case", ["no-database", "not-a-database", "bad-since", "relative-home"])
def test_f9_exit_2_when_no_report_can_be_made(home, case, tmp_path):
    if case == "not-a-database":
        (home / "knowledge.db").write_bytes(b"not a database at all " * 100)
    elif case != "no-database":
        _graph(home, [])
    args = ["--since", "yesterday"] if case == "bad-since" else []
    target = "relative" if case == "relative-home" else home
    proc = subprocess.run(
        [sys.executable, "-B", str(REPORT), "--home", str(target), *args],
        capture_output=True, text=True, env=_env(home), cwd=tmp_path, timeout=60)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert proc.stdout == ""
    assert "Traceback" not in proc.stderr
    if case == "no-database":
        assert not (home / "knowledge.db").exists()


def test_f9_home_defaults_to_engram_home(home):
    _graph(home, [("ob_7001", "observation", _at(1))])
    _write_lines(home, [_line("ob_7001")])
    proc = subprocess.run([sys.executable, "-B", str(REPORT)], capture_output=True, text=True,
                          env=_env(home), timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "matches: 1" in proc.stdout
