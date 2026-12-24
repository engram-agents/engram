"""The in-turn recall memory, one for each mind (engram 5368).

The hook is loaded by path and driven through main() with a temporary ENGRAM_HOME. engram_idf and the
recall daemon are stand-ins: the words of a command that begin with "term" are its terms, and the daemon
answers with the ids of `seat.answer`. What the state module itself does with paths, links and ids has its
own tests; here the question is what the hook passes to it and what it shows.
"""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import engram_state
from engram_state import Mind, StateStore

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "engram"
HOOK = SRC / "hooks" / "claude" / "engram-lesson-tripwire-hook.py"
NAME = "in-turn-recall"
TP = "transcript-path"
SID = "recall-session"
DAY = 86400
HINT = "ENGRAM in-turn recall"
LESSON = "Check the guard first."

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")


def fake_idf():
    from engram_idf import JUNK_STOPLIST
    fake = types.ModuleType("engram_idf")
    fake.extract_keywords = lambda conn, text, min_idf=4.0, top_k=5, stopwords=None, n_docs=None: [
        (w, 7.5) for w in text.split() if w.startswith("term")][:top_k]
    fake.STOPWORDS = frozenset()
    fake.JUNK_STOPLIST = JUNK_STOPLIST
    return fake


def daemon_answer(ids):
    return {"match_count": len(ids), "special_nodes": [],
            "top_claims": [{"id": i, "type": "observation", "recall_summary": "summary of " + i} for i in ids],
            "matched_ids": list(ids)}


def prepare_home(home, **recall):
    home.mkdir(exist_ok=True)
    (home / "sessions").mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps(
        {"auto_surface": {"in_turn_recall": dict({"enabled": True}, **recall)}}))
    conn = sqlite3.connect(home / "knowledge.db")
    conn.execute("CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, type TEXT, claim TEXT, is_current INT, "
                 "memory_status TEXT, metadata TEXT, recall_summary TEXT)")
    conn.execute("INSERT OR REPLACE INTO nodes VALUES ('lsn', 'lesson', 'A lesson.', 1, 'active', ?, NULL)",
                 (json.dumps({"situation_pattern": "danger-cmd", "scaffolding_nudge": LESSON}),))
    conn.commit()
    conn.close()


def load(tag):
    spec = importlib.util.spec_from_file_location("tripwire_minds_%s" % tag, HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Seat:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.mp = tmp_path, monkeypatch
        self.home = tmp_path / "data"
        prepare_home(self.home)
        monkeypatch.setenv("ENGRAM_HOME", str(self.home))
        monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
        monkeypatch.setitem(sys.modules, "engram_idf", fake_idf())
        self.store = StateStore(self.home)
        self.queries = []
        self.answer = ["ob_1"]
        self.mod = load(tmp_path.name)
        monkeypatch.setattr(self.mod, "_query_recall_daemon", self.daemon)
        self.transcripts = tmp_path / "transcripts"
        self.transcripts.mkdir()

    def daemon(self, query, top_k=5):
        self.queries.append(query)
        return daemon_answer(self.answer)

    def path(self, sid=SID):
        path = self.transcripts / (sid + ".jsonl")
        path.write_text("words")
        return str(path)

    def payload(self, command="termalpha", sid=SID, agent=None, **extra):
        out = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": command}}
        if "transcript_path" not in extra:
            out["transcript_path"] = self.path(sid)
        if agent is not None:
            out["agent_id"] = agent
        out.update(extra)
        return out

    def fire(self, command="termalpha", **kw):
        """The additionalContext of one run of main(); "" when nothing was printed. Exit 0 in all."""
        payload = self.payload(command, **kw)
        out = io.StringIO()
        with self.mp.context() as patch:
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
            patch.setattr(sys, "stdout", out)
            try:
                self.mod.main()
            except SystemExit as stop:
                assert not stop.code
        text = out.getvalue()
        return json.loads(text)["hookSpecificOutput"]["additionalContext"] if text else ""

    def leaf(self, sid=SID, agent=None):
        return self.home / "state" / "minds" / sid / ("main" if agent is None else "helper-" + agent)

    def memory_file(self, sid=SID, agent=None):
        return self.leaf(sid, agent) / (NAME + ".json")

    def memory(self, sid=SID, agent=None):
        return json.loads(self.memory_file(sid, agent).read_text())

    def terms(self, sid=SID, agent=None):
        return [t for _, ts in self.memory(sid, agent)["terms"] for t in ts]

    def ids(self, sid=SID, agent=None):
        return [i for _, i in self.memory(sid, agent)["ids"]]

    def plant(self, value, sid=SID, agent=None):
        self.store.write(NAME, Mind(sid, agent), value)

    def shown(self, sid=SID):
        path = self.leaf(sid) / "shown.jsonl"
        return [i for line in path.read_text().splitlines() for i in json.loads(line)["ids"]] if path.exists() else []

    def fire_ledger(self):
        path = self.home / "in-turn-recall-ledger.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def probe(self, sid=SID):
        (self.home / "probe" / "mods-recall" / sid).mkdir(parents=True)

    def route_ledger(self, sid=SID):
        path = self.home / "probe" / "mods-recall" / sid / "routes" / "tool_recall.jsonl"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def seat(tmp_path, monkeypatch):
    return Seat(tmp_path, monkeypatch)


# ---------------------------------------------------------------- what reaches prepare

@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize("agent", [None, "a1"])
def test_the_right_mind_name_and_harness_word_reach_prepare(seat, agent, harness):
    asked = []
    real = StateStore.prepare

    def spy(store, payload, harness, name):
        mind = real(store, payload, harness, name)
        asked.append((str(store.data_dir), payload["session_id"], payload.get("agent_id"), harness, name, mind))
        return mind

    seat.mp.setattr(StateStore, "prepare", spy)
    seat.mp.setattr(seat.mod, "detect_harness", lambda: harness)
    assert HINT in seat.fire(agent=agent)
    assert asked[0] == (str(seat.home), SID, agent, harness, NAME, Mind(SID, agent))
    # the second call is the shown record, for the same mind
    assert [(a[4], a[5]) for a in asked[1:]] == [("shown", Mind(SID, agent))]


def test_the_memory_is_kept_in_the_folder_of_the_mind(seat):
    before = time.time()
    seat.answer = ["ob_1", "ob_2"]
    assert HINT in seat.fire("termalpha termbeta", agent="a1")
    value = seat.memory(agent="a1")
    assert sorted(value) == ["ids", "last_fire_ts", "terms"]
    assert before <= value["last_fire_ts"] <= time.time()
    assert value["terms"] == [[value["last_fire_ts"], ["termalpha", "termbeta"]]]
    assert value["ids"] == [[value["last_fire_ts"], "ob_1"], [value["last_fire_ts"], "ob_2"]]
    assert not seat.memory_file().exists()
    assert not (seat.home / "in-turn-recall-state.json").exists()
    assert not (seat.home / "in-turn-recall-state.json.lock").exists()


def test_the_old_file_is_neither_read_nor_touched(seat):
    old = seat.home / "in-turn-recall-state.json"
    old.write_text(json.dumps({"recent_term_sets": [["termalpha"]], "recent_ids": ["ob_1"], "last_fire_ts": 1}))
    at = old.stat().st_mtime_ns
    assert "[ob_1]" in seat.fire()
    assert old.stat().st_mtime_ns == at and "last_fire_ts\": 1}" in old.read_text()


def test_only_the_newest_10_term_sets_and_30_ids_are_kept(seat):
    now = time.time()
    seat.plant({"last_fire_ts": now, "terms": [[now, ["term%d" % i]] for i in range(10)],
                "ids": [[now, "x%d" % i] for i in range(30)]})
    assert HINT in seat.fire()
    assert seat.terms() == ["term%d" % i for i in range(1, 10)] + ["termalpha"]
    assert seat.ids() == ["x%d" % i for i in range(1, 30)] + ["ob_1"]


# ---------------------------------------------------------------- one memory for each mind

def test_two_helpers_and_their_parent_with_the_in_context_exclusion_off(seat):
    for agent in ("a1", "a2", None):
        assert "[ob_1]" in seat.fire(agent=agent), agent
    for agent in ("a1", "a2", None):
        assert seat.fire(agent=agent) == "", agent  # each remembers its own


def test_two_sessions_with_the_in_context_exclusion_off(seat):
    assert "[ob_1]" in seat.fire(sid="one")
    assert "[ob_1]" in seat.fire(sid="two")


def test_a_helper_call_creates_nothing_in_main(seat):
    assert HINT in seat.fire(agent="a1")
    assert sorted(os.listdir(seat.home / "state" / "minds" / SID)) == ["helper-a1"]


# ---------------------------------------------------------------- what creates nothing

@pytest.mark.parametrize("command,recall", [("plain words", {}), ("termalpha", {"enabled": False})],
                         ids=["no-terms", "disabled"])
def test_a_call_that_shows_nothing_creates_nothing(seat, command, recall):
    prepare_home(seat.home, **recall)
    assert seat.fire(command) == ""
    assert not (seat.home / "state").exists()


@pytest.mark.parametrize("payload", [{"sid": "BAD SESSION"}, {"agent": "BAD ID"}], ids=["session", "agent"])
def test_a_bad_id_gives_no_recall_and_nothing_on_disk(seat, payload):
    assert seat.fire("danger-cmd termalpha", **payload).count(LESSON) == 1
    assert seat.queries == [] and not (seat.home / "state").exists()
    assert seat.fire_ledger() == []


def test_a_call_with_no_payload_gives_no_recall_and_nothing_on_disk(seat):
    record = {}
    assert seat.mod.check_in_turn_recall("termalpha", None, record) == ""
    assert record == {} and not (seat.home / "state").exists() and seat.fire_ledger() == []


def test_a_memory_that_stops_the_gates_is_not_written(seat):
    assert HINT in seat.fire()
    at = seat.memory_file().stat().st_mtime_ns
    record = seat.leaf() / (TP + ".json")
    record.unlink()
    assert seat.fire() == ""
    assert seat.memory_file().stat().st_mtime_ns == at and not record.exists()


# ---------------------------------------------------------------- the record comes first

def test_the_record_is_there_before_the_first_write_of_the_memory(seat):
    seen = []
    real = StateStore.update

    def update(store, name, mind, fn, best_effort=False):
        if name == NAME:
            seen.append(sorted(os.listdir(seat.leaf())) if seat.leaf().is_dir() else None)
        return real(store, name, mind, fn, best_effort)

    seat.mp.setattr(StateStore, "update", update)
    assert HINT in seat.fire()
    assert seen == [[TP + ".json", TP + ".lock"]]


def test_a_folder_removed_while_the_session_lives_is_made_again(seat):
    assert HINT in seat.fire()
    shutil.rmtree(seat.home / "state" / "minds" / SID)
    assert HINT in seat.fire()
    assert seat.terms() == ["termalpha"]
    assert json.loads((seat.leaf() / (TP + ".json")).read_text()) == {"path": seat.path()}


# ---------------------------------------------------------------- no transcript path

_NO_PATH = [("absent", None), ("null", None), ("relative", "a/relative.jsonl"), ("nul", "/tmp/a\x00b")]


@pytest.mark.parametrize("kind,value", _NO_PATH, ids=[k for k, _ in _NO_PATH])
def test_without_a_usable_path_the_memory_works_and_no_record_is_written(seat, kind, value):
    payload = {"transcript_path": value}
    if kind == "absent":
        payload = {"transcript_path": None}
        real = seat.payload
        seat.mp.setattr(seat, "payload", lambda *a, **k: {
            key: v for key, v in real(*a, **k).items() if key != "transcript_path"})
    assert HINT in seat.fire(**payload)
    assert seat.fire(**payload) == ""
    assert seat.terms() == ["termalpha"]
    assert not (seat.leaf() / (TP + ".json")).exists()


def _eight_dates(seat, first):
    """Cleanup on eight dates, the first of them `first` days from now."""
    now = time.time()
    for day in range(first, first + 8):
        with contextlib.redirect_stderr(io.StringIO()):
            seat.store.cleanup("another-session", now=now + day * DAY)


@pytest.mark.parametrize("how", ["no-path", "a-path-that-names-no-file"])
def test_through_cleanup_the_folder_stays_at_89_quiet_days_and_is_due_at_91(seat, how):
    if how == "no-path":
        assert HINT in seat.fire(transcript_path=None)
    else:  # the path built for a helper, under the session's own transcript
        assert HINT in seat.fire(agent="a1")
        record = json.loads((seat.leaf(agent="a1") / (TP + ".json")).read_text())["path"]
        assert record.endswith("/%s/subagents/agent-a1.jsonl" % SID) and not os.path.exists(record)
    folder = seat.home / "state" / "minds" / SID
    _eight_dates(seat, 82)
    assert folder.is_dir()
    _eight_dates(seat, 91)
    assert not folder.exists()


# ---------------------------------------------------------------- when the memory cannot be kept

def _nothing_left_the_function(seat, context):
    assert HINT not in context and LESSON in context
    assert seat.shown() == [] and seat.fire_ledger() == [] and seat.route_ledger() == []


def test_a_busy_update_costs_that_call_its_hint_and_the_next_one_shows_it(seat):
    assert HINT in seat.fire("termfirst")
    (seat.home / "in-turn-recall-ledger.jsonl").unlink()
    (seat.leaf() / "shown.jsonl").unlink()
    seat.probe()
    seat.answer = ["ob_2"]
    fd = os.open(seat.leaf() / (NAME + ".lock"), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _nothing_left_the_function(seat, seat.fire("danger-cmd termalpha"))
    finally:
        os.close(fd)
    assert "[ob_2]" in seat.fire("danger-cmd termalpha")
    assert seat.shown() == ["ob_2"] and len(seat.fire_ledger()) == 1 and len(seat.route_ledger()) == 1


def test_an_exception_after_the_rendering_leaves_nothing_behind(seat):
    seat.probe()
    real = StateStore.update

    def update(store, name, mind, fn, best_effort=False):
        def fails(value):
            fn(value)
            raise RuntimeError("after the rendering")
        return real(store, name, mind, fails, best_effort)

    with seat.mp.context() as patch:
        patch.setattr(StateStore, "update", update)
        _nothing_left_the_function(seat, seat.fire("danger-cmd termalpha"))
    assert seat.queries == ["termalpha"] and not seat.memory_file().exists()
    assert "[ob_1]" in seat.fire("danger-cmd termalpha")


@pytest.mark.parametrize("status", ["busy", "no_mind", "unreadable", "too_large", "corrupt"])
@pytest.mark.parametrize("found", [True, False], ids=["hits", "no-matches"])
def test_an_update_that_is_not_ok_lets_nothing_out(seat, status, found):
    seat.probe()
    if not found:
        seat.answer = []
    record = {}

    def update(store, name, mind, fn, best_effort=False):
        fn({})
        return status

    seat.mp.setattr(StateStore, "update", update)
    out = seat.mod.check_in_turn_recall("termalpha", seat.payload(), record)
    assert seat.queries == ["termalpha"]
    assert out == "" and record == {}
    assert seat.fire_ledger() == [] and seat.route_ledger() == []


def test_an_unreadable_memory_gives_no_recall_and_the_tripwire_stays(seat):
    seat.memory_file().mkdir(parents=True)
    seat.probe()
    _nothing_left_the_function(seat, seat.fire("danger-cmd termalpha"))
    assert seat.queries == []


def test_a_corrupt_memory_is_set_aside_and_starts_over(seat):
    assert HINT in seat.fire("termfirst")
    seat.memory_file().write_text("{bad")
    assert HINT in seat.fire("termfirst")
    assert seat.terms() == ["termfirst"]
    assert (seat.leaf() / (NAME + ".corrupt")).read_text() == "{bad"


def test_a_prepare_that_raises_leaves_the_tripwire(seat):
    def boom(*a, **k):
        raise engram_state.UndeclaredState("x")

    seat.mp.setattr(StateStore, "prepare", boom)
    seat.probe()
    _nothing_left_the_function(seat, seat.fire("danger-cmd termalpha"))
    assert not (seat.home / "state").exists()


def test_at_the_helper_cap_a_new_helper_gets_nothing_and_the_others_go_on(seat):
    seat.mp.setattr(engram_state, "MAX_HELPER_FOLDERS", 1)
    assert HINT in seat.fire(agent="a1")
    context = seat.fire("danger-cmd termalpha", agent="a2")
    assert HINT not in context and LESSON in context
    assert not seat.leaf(agent="a2").exists()
    assert HINT in seat.fire(agent=None)
    seat.answer = ["ob_2"]
    assert "[ob_2]" in seat.fire("termbeta", agent="a1")


# ---------------------------------------------------------------- the second look, under the lock

@pytest.mark.parametrize("other,recall", [
    (lambda now: {"last_fire_ts": 0, "terms": [[now, ["termalpha"]]], "ids": []}, {}),
    (lambda now: {"last_fire_ts": now, "terms": [], "ids": []}, {"cooldown_seconds": 600}),
], ids=["known-terms", "cooldown"])
def test_the_gates_are_looked_at_again_with_the_locked_value(seat, other, recall):
    """Another call of this mind wrote between the first look and the lock."""
    prepare_home(seat.home, **recall)
    real = StateStore.update
    value = other(time.time())

    def update(store, name, mind, fn, best_effort=False):
        store.write(name, mind, value)
        return real(store, name, mind, fn, best_effort)

    seat.mp.setattr(StateStore, "update", update)
    seat.probe()
    _nothing_left_the_function(seat, seat.fire("danger-cmd termalpha"))
    assert seat.queries == [] and seat.memory() == value
    seat.memory_file().unlink()  # or the first look would stop the next call
    # called directly: main() would hide an error
    assert seat.mod.check_in_turn_recall("termalpha", seat.payload()) == ""


def test_a_call_in_the_pause_after_a_hint_stops_before_any_work(seat, monkeypatch):
    prepare_home(seat.home, cooldown_seconds=9999)
    assert HINT in seat.fire()
    done = []
    monkeypatch.setattr(seat.mod, "connect_regular_ro", lambda *a, **k: done.append("database"))
    monkeypatch.setattr(StateStore, "prepare", lambda *a, **k: done.append("prepare"))
    assert seat.mod.check_in_turn_recall("termbeta", seat.payload("termbeta")) == ""
    assert done == []


def test_the_daemon_is_asked_for_the_new_terms_and_all_terms_are_remembered(seat):
    seat.fire("termalpha")
    seat.fire("termalpha termbeta")
    assert seat.queries == ["termalpha", "termbeta"]
    assert [ts for _, ts in seat.memory()["terms"]] == [["termalpha"], ["termalpha", "termbeta"]]


# ---------------------------------------------------------------- age and shape

def test_entries_older_than_14_days_or_from_the_future_go_at_the_next_write(seat):
    now = time.time()
    ages = {"old": now - 15 * DAY, "kept": now - 13 * DAY, "future": now + DAY}
    seat.plant({"last_fire_ts": now - DAY, "terms": [[t, ["term" + n]] for n, t in ages.items()],
                "ids": [[t, "id-" + n] for n, t in ages.items()]})
    assert HINT in seat.fire()
    assert seat.terms() == ["termkept", "termalpha"]
    assert seat.ids() == ["id-kept", "ob_1"]


@pytest.mark.parametrize("ahead", [60, 30 * DAY, float("inf")], ids=["a-minute", "30-days", "no-end"])
@pytest.mark.parametrize("cooldown", [0, 60])
def test_a_last_fire_from_the_future_holds_no_hint_back(seat, ahead, cooldown):
    prepare_home(seat.home, cooldown_seconds=cooldown)
    seat.plant({"last_fire_ts": time.time() + ahead, "terms": [], "ids": []})
    assert HINT in seat.fire()
    assert seat.memory()["last_fire_ts"] <= time.time()


@pytest.mark.parametrize("value", [
    {"recent_ids": ["ob_1"], "recent_term_sets": [["termalpha"]], "last_fire_ts": 1.0},
    {"last_fire_ts": "soon", "terms": [], "ids": []},
    {"last_fire_ts": 0, "terms": "termalpha", "ids": []},
    {"last_fire_ts": 0, "terms": [["t", ["termalpha"]]], "ids": []},
    {"last_fire_ts": 0, "terms": [[1.0, "termalpha"]], "ids": []},
    {"last_fire_ts": 0, "terms": [[1.0, [["termalpha"]]]], "ids": []},
    {"last_fire_ts": 0, "terms": [], "ids": [["ob_1"]]},
    {"last_fire_ts": 0, "terms": [], "ids": [[1.0, ["ob_1"]]]},
], ids=["old-shape", "last", "terms", "time", "not-a-list", "nested", "short", "id-list"])
def test_a_value_of_another_shape_reads_as_empty(seat, value):
    seat.plant(value)
    assert "[ob_1]" in seat.fire()
    assert seat.terms() == ["termalpha"] and seat.ids() == ["ob_1"]


def test_an_old_session_with_no_memory_gets_one_repeated_hint_at_most(seat):
    path = Path(seat.path())
    path.write_text("[ob_1] was shown before\n" * 20000)
    assert "[ob_1]" in seat.fire()
    assert seat.fire() == ""
    assert seat.fire("termbeta") == ""  # ob_1 is remembered now


def _start(seat, source):
    """The stdout of the start hook for the same session."""
    payload = {"session_id": SID, "transcript_path": seat.path(), "source": source, "hook_event_name": "SessionStart"}
    done = subprocess.run([sys.executable, str(HOOK.with_name("engram-state-start-hook.py"))], text=True,
                          input=json.dumps(payload), capture_output=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
    return done.stdout


@pytest.mark.parametrize("source", ["resume", "compact"])
@pytest.mark.parametrize("before, told", [("nothing at all", True), ("a call with no new term", True),
                                          ("a search with no match", False), ("a hint", False),
                                          ("a hint with no path named", False), ("a start", False)])
def test_which_session_is_told_that_it_starts_empty(seat, source, before, told):
    """The line is for a session that ran before the update (no start hook had run for it) and has made no
    search since. A search saves a memory, also when it finds nothing; a start writes the record."""
    if before == "a call with no new term":
        assert seat.fire("nothing") == ""
    elif before == "a search with no match":
        seat.answer = []
        assert seat.fire("termalpha") == "" and seat.queries == ["termalpha"]
    elif before == "a hint":
        assert HINT in seat.fire("termalpha")
    elif before == "a hint with no path named":
        assert HINT in seat.fire("termalpha", transcript_path=None)
    elif before == "a start":
        assert _start(seat, "startup") == ""
    said = _start(seat, source)
    assert ("so it starts empty" in said) is told and bool(said) is told
    assert _start(seat, source) == ""


@pytest.mark.parametrize("module, error", [
    ("def broken(:\n", "SyntaxError"),
    ("raise RuntimeError('/a/path')\n", "RuntimeError"),
    ("class Mind:\n    from_hook = staticmethod(lambda payload: None)\n\n"
     "class StateStore:\n    def __init__(self, home):\n        pass\n", "AttributeError"),
], ids=["syntax", "raises", "older"])
def test_a_state_module_that_does_not_work_is_said_once_a_call(seat, capsys, module, error):
    """No recall, the lesson as before, and one stderr line with the class name only."""
    broken = seat.tmp / "broken"
    broken.mkdir()
    (broken / "engram_state.py").write_text(module)
    seat.mp.delitem(sys.modules, "engram_state")
    seat.mp.setattr(seat.mod, "_resolve_runtime_dir", lambda: str(broken))
    said = seat.fire("danger-cmd termalpha")
    assert LESSON in said and HINT not in said
    assert [x for x in capsys.readouterr().err.splitlines() if x.startswith("in-turn-recall:")] == [
        "in-turn-recall: no recall at this call: " + error]
    assert not (seat.home / "state").exists()
    seat.mp.delitem(sys.modules, "engram_state", raising=False)
    with seat.mp.context() as patch:
        patch.setattr(sys, "stderr", None)  # what Python sets when the descriptor is closed
        assert seat.fire("danger-cmd termalpha") == said


# ---------------------------------------------------------------- two processes

_CHILD = r"""
import importlib.util, json, os, sys, time, types
from pathlib import Path
job = json.loads(sys.argv[1])
sys.path.insert(0, job["src"])
sys.path.insert(0, job["tests"])
import test_recall_memory_5368 as t
sys.modules["engram_idf"] = t.fake_idf()
mod = t.load("child")

def daemon(query, top_k=5):
    Path(job["inside"]).touch()
    limit = time.monotonic() + 30
    while job["go"] and not os.path.exists(job["go"]) and time.monotonic() < limit:
        time.sleep(0.005)
    return t.daemon_answer(["ob_1"])

mod._query_recall_daemon = daemon
print("RESULT:" + json.dumps(mod.check_in_turn_recall("termalpha", job["payload"])))
"""


def _child(seat, name, payload, wait):
    job = {"src": str(SRC), "tests": str(REPO / "tests"), "inside": str(seat.tmp / (name + ".inside")),
           "go": str(seat.tmp / "go") if wait else "", "payload": payload}
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("ENGRAM_RUNTIME_DIR", None)
    assert env["ENGRAM_HOME"] == str(seat.home)
    return subprocess.Popen([sys.executable, "-c", _CHILD, json.dumps(job)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env, cwd=str(seat.tmp))


def _result(proc):
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    return json.loads(out.split("RESULT:", 1)[1])


def _two_at_once(seat, first, second):
    """The first is held inside the daemon call, under its lock, while the second runs to its end."""
    held = _child(seat, "first", first, True)
    try:
        limit = time.monotonic() + 30
        while not (seat.tmp / "first.inside").exists() and time.monotonic() < limit:
            assert held.poll() is None
            time.sleep(0.005)
        other = _result(_child(seat, "second", second, False))
    finally:
        (seat.tmp / "go").touch()
    return _result(held), other


def test_one_mind_in_two_processes_at_once_shows_once(seat):
    first, second = _two_at_once(seat, seat.payload(), seat.payload())
    assert HINT in first and second == ""
    assert seat.terms() == ["termalpha"] and seat.ids() == ["ob_1"]


@pytest.mark.parametrize("agents", [(None, "a1"), ("a1", "a2")], ids=["main-and-helper", "two-helpers"])
def test_two_minds_at_once_both_show(seat, agents):
    first, second = _two_at_once(seat, seat.payload(agent=agents[0]), seat.payload(agent=agents[1]))
    assert HINT in first and HINT in second


# ---------------------------------------------------------------- the fire ledger

def test_one_ledger_line_is_one_write(seat):
    writes = []
    real = os.write

    def write(fd, data):
        writes.append(bytes(data))
        return real(fd, data)

    seat.mp.setattr(seat.mod.os, "write", write)
    seat.mod._append_ledger(lambda: {"a": "x" * 100000})
    assert writes == [(json.dumps({"a": "x" * 100000}) + "\n").encode()]
    assert seat.fire_ledger() == [{"a": "x" * 100000}]


_APPENDER = r"""
import sys
sys.path.insert(0, sys.argv[1])
import test_recall_memory_5368 as t
mod = t.load("appender")
for i in range(2000):
    mod._append_ledger(lambda: {"who": sys.argv[2], "i": i, "pad": "x" * 6000})
"""


def test_two_processes_append_2000_lines_each(seat):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(SRC))
    procs = [subprocess.Popen([sys.executable, "-c", _APPENDER, str(REPO / "tests"), who], env=env,
                              cwd=str(seat.tmp)) for who in ("a", "b")]
    for proc in procs:
        assert proc.wait(timeout=120) == 0
    rows = seat.fire_ledger()
    assert sorted((r["who"], r["i"]) for r in rows) == [(w, i) for w in "ab" for i in range(2000)]
