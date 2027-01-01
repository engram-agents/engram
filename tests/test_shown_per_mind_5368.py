"""The shown record, one for each mind (engram 5368).

A mind is one context window: a main session, or one helper (the payload has an `agent_id`). Both live
recall hooks are loaded by path and driven through main() with a temporary ENGRAM_HOME and HOME.
`engram_idf` and the recall daemon are stand-ins. What is asked is what a hook prints and which files
it leaves, so most cells do not know where the record lives. Cells 1 to 8 are numbered as in the
design.
"""

from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "engram"
HOOK_DIR = SRC / "hooks" / "claude"
if str(HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(HOOK_DIR))
if str(SRC) not in sys.path:
    sys.path.append(str(SRC))
import _hooklib  # noqa: E402

SID = "shown-session"
STARTED = "2026-10-09T00:00:00+00:00"
OLD = "2026-10-01T00:00:00+00:00"
NEW = "2026-10-09T05:00:00+00:00"
ID_RE = re.compile(r"\[([a-z]{2}_\d+)\]")
ROUTES = ("prompt", "tool")

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")


def nid(n):
    # built, never spelled: the repo's gate against new node ids scans tests too
    return "ob_%d" % (1000 + n)  # four digits: the summary reader takes no shorter id


X = nid(1)


def fake_idf():
    from engram_idf import JUNK_STOPLIST
    fake = types.ModuleType("engram_idf")
    fake.extract_keywords = lambda conn, text, min_idf=4.0, top_k=5, stopwords=None, n_docs=None: [
        (w, 7.5) for w in text.split() if w.startswith("term")][:top_k]
    fake.STOPWORDS = frozenset()
    fake.JUNK_STOPLIST = JUNK_STOPLIST
    return fake


def entry(node, created=OLD):
    return {"id": node, "type": "observation", "claim": "claim " + node, "confidence": 0.85,
            "created_at": created, "created_ago": "5d", "created_minutes_ago": 100000,
            "recall_summary": "summary " + node, "recall_keywords": ["kw"]}


def answer(nodes, created=None):
    rows = [entry(n, (created or {}).get(n, OLD)) for n in nodes]
    return {"match_count": len(nodes), "matched_ids": list(nodes), "matched_meta": rows,
            "special_nodes": [], "top_claims": rows, "age": {}, "issues": {}}


class Seat:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.mp = tmp_path, monkeypatch
        self.home = tmp_path / "data"
        (self.home / "sessions").mkdir(parents=True)
        (tmp_path / "userhome").mkdir()
        monkeypatch.setenv("ENGRAM_HOME", str(self.home))
        monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
        monkeypatch.setitem(sys.modules, "engram_idf", fake_idf())
        monkeypatch.setitem(sys.modules, "context_tracker", types.SimpleNamespace(
            estimate_usage=lambda *a, **kw: None, format_drowsiness=lambda *a, **kw: ""))
        self.config(exclusion=True)
        conn = sqlite3.connect(self.home / "knowledge.db")
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, claim TEXT, is_current INT, "
                     "memory_status TEXT, metadata TEXT, recall_summary TEXT, focused_at TEXT)")
        conn.execute("INSERT INTO nodes (id, is_current) VALUES ('seed', 1)")  # an empty graph has no recall
        conn.commit()
        conn.close()
        self.marker()
        self.answer = answer([X])
        self.fires = 0
        self.err = ""
        self.surface = self._load("engram-surface-hook.py")
        self.tripwire = self._load("engram-lesson-tripwire-hook.py")
        self._stub()

    def _load(self, name):
        tag = "%s_%s" % (name.split(".")[0].replace("-", "_"), self.tmp.name)
        spec = importlib.util.spec_from_file_location(tag, HOOK_DIR / name)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _stub(self):
        mp, mod = self.mp, self.surface
        mp.setattr(mod, "query_daemon", lambda *a, **kw: self.answer)
        mp.setattr(mod, "query_fts_fallback", lambda *a, **kw: None)
        mp.setattr(mod, "_get_auto_surface_config", lambda: {
            "idf_gate_enabled": False, "short_prompt_threshold_chars": 0, "prev_response_tail_chars": 0})
        mp.setattr(mod, "check_principle_triggers_full", lambda *a, **kw: ("", []))
        for name, result in (("check_error_patterns", None), ("_query_attached_packs", []),
                             ("check_write_reminder", ""), ("check_repair_marker", ""),
                             ("check_feeling_nudge_marker", ""), ("check_warm_briefing", ""),
                             ("format_nap_warning", ""), ("_check_mcp_write_tool_marker", (True, None)),
                             ("_check_db_liveness", (True, "ok")), ("detect_harness", "claude-code")):
            mp.setattr(mod, name, lambda *a, _r=result, **kw: _r)
        mp.setattr(self.tripwire, "_query_recall_daemon", lambda q, top_k=5: self.answer)

    def config(self, exclusion):
        (self.home / "config.json").write_text(json.dumps({
            "recall_in_context_exclusion": {"enabled": exclusion},
            "auto_surface": {"in_turn_recall": {"enabled": True, "cooldown_seconds": 0}}}))

    def marker(self, count=0, summary=()):
        transcript = ""
        if summary:
            path = self.tmp / "transcript.jsonl"
            path.write_text(json.dumps({"type": "user", "isCompactSummary": True,
                                        "message": {"content": "seen: " + " ".join(summary)}},
                                       separators=(",", ":")) + "\n")
            transcript = str(path)
        (self.home / "sessions" / (SID + ".json")).write_text(json.dumps(
            {"session_id": SID, "started_at": STARTED, "compaction_count": count,
             "transcript_path": transcript}))

    def pin(self, node):
        conn = sqlite3.connect(self.home / "knowledge.db")
        conn.execute("INSERT INTO nodes (id, type, claim, is_current, focused_at) VALUES (?, 'observation', "
                     "'c', 1, ?)", (node, NEW))
        conn.commit()
        conn.close()

    def probe(self):
        (self.home / "probe" / "mods-recall" / SID).mkdir(parents=True)

    def ledger(self, route):
        name = {"prompt": "prompt_surface", "tool": "tool_recall"}[route]
        path = self.home / "probe" / "mods-recall" / SID / "routes" / (name + ".jsonl")
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def fire(self, route="tool", agent=None, sid=SID, **extra):
        """What one run of a hook's main() printed. It exits 0 in all cases."""
        self.fires += 1
        payload = {"session_id": sid, "transcript_path": ""}
        if agent is not None:
            payload["agent_id"] = agent
        payload.update(extra)
        if route == "prompt":
            mod = self.surface
            payload["prompt"] = "how do we rank recall, question %d?" % self.fires
        else:
            mod = self.tripwire
            # the hint memory of the in-turn recall would hide a node on its own: forget it
            for old in self.home.glob("state/minds/*/*/in-turn-recall.json"):
                old.unlink()
            payload.update(tool_name="Bash", tool_input={"command": "termalpha%d" % self.fires})
        out, err = io.StringIO(), io.StringIO()
        with self.mp.context() as patch:
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
            patch.setattr(sys, "stdout", out)
            patch.setattr(sys, "stderr", err)
            try:
                mod.main()
            except SystemExit as stop:
                assert not stop.code
        self.err = err.getvalue()
        return out.getvalue()

    def shown(self, route="tool", agent=None, sid=SID, **extra):
        """The node ids in what one run printed."""
        return ID_RE.findall(self.fire(route, agent, sid, **extra))

    def records(self):
        """Every file under the data folder or the home that holds a shown record, or a lock of one."""
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob("*shown.*") if p.is_file())

    def forget_records(self):
        for path in self.tmp.rglob("*shown.jsonl"):
            path.unlink()

    def record(self, agent=None):
        path = self.home / "state" / "minds" / SID / ("main" if agent is None else "helper-" + agent) / "shown.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def seat(tmp_path, monkeypatch):
    return Seat(tmp_path, monkeypatch)


# ---------------------------------------------------------------- 1: main and helper do not share

@pytest.mark.parametrize("route", ROUTES)
def test_cell1_what_the_parent_was_shown_still_reaches_the_helper(seat, route):
    assert seat.shown(route) == [X]
    assert seat.shown(route, agent="h1") == [X]


@pytest.mark.parametrize("route", ROUTES)
def test_cell1_what_the_helper_was_shown_still_reaches_the_parent(seat, route):
    assert seat.shown(route, agent="h1") == [X]
    assert seat.shown(route) == [X]


# ---------------------------------------------------------------- 2: a helper's own record

@pytest.mark.parametrize("route", ROUTES)
def test_cell2_a_helper_is_not_shown_the_same_node_twice_and_another_helper_still_gets_it(seat, route):
    assert seat.shown(route, agent="h1") == [X]
    assert seat.shown(route, agent="h1") == []
    assert seat.shown(route, agent="h2") == [X]


@pytest.mark.parametrize("route", ROUTES)
def test_cell2_a_helper_counts_every_row_of_its_own_whatever_the_window(seat, route):
    seat.marker(count=1)
    assert seat.shown(route, agent="h1") == [X]
    seat.marker(count=3)
    assert seat.shown(route, agent="h1") == []


@pytest.mark.parametrize("route", ROUTES)
def test_the_parent_counts_only_the_rows_of_its_context_window(seat, route):
    seat.marker(count=1)
    assert seat.shown(route) == [X]
    assert seat.shown(route) == []
    seat.marker(count=2)
    assert seat.shown(route) == [X]


# ---------------------------------------------------------------- 3 and 4: the parent's other sources

def _made_after_start(seat):
    seat.answer = answer([X], created={X: NEW})


def _pinned(seat):
    seat.pin(X)


def _in_summary(seat):
    seat.marker(count=1, summary=[X])


SOURCES = [_made_after_start, _pinned, _in_summary]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("source", SOURCES, ids=["created", "focused", "summary"])
def test_cell3_the_parents_sources_do_not_silence_a_helper(seat, source, route):
    source(seat)
    assert seat.shown(route, agent="h1") == [X]


@pytest.mark.parametrize("route", ROUTES)
def test_cell4_a_node_in_the_last_summary_is_dropped_for_the_parent(seat, route):
    _in_summary(seat)
    assert seat.shown(route) == []


# ---------------------------------------------------------------- 4b: new or pinned is not "seen" (#5418)

@pytest.mark.parametrize("route", ROUTES)
def test_a_node_a_helper_made_after_the_start_reaches_the_parent_once(seat, route):
    """The case of the issue: `created_at` is after the session's start, and only the helper has seen the node."""
    _made_after_start(seat)
    assert seat.shown(route, agent="h1") == [X]
    assert seat.shown(route) == [X]
    assert seat.shown(route) == []  # now it was shown


@pytest.mark.parametrize("route", ROUTES)
def test_a_pinned_node_reaches_the_parent_once(seat, route):
    """The start text can cut a pin, so a pin is no evidence that the parent has read it."""
    _pinned(seat)
    assert seat.shown(route) == [X]
    assert seat.shown(route) == []


@pytest.mark.parametrize("route", ROUTES)
def test_the_parents_check_never_reads_the_pins(seat, route, monkeypatch):
    asked = []
    monkeypatch.setattr(_hooklib, "_focused_ids", lambda *a, **kw: asked.append(1) or (set(), True))
    assert seat.shown(route) == [X]
    assert seat.shown(route) == []  # the check did run
    assert asked == []


@pytest.mark.parametrize("route", ROUTES)
def test_without_the_owners_client_a_node_that_was_shown_is_still_dropped(seat, route):
    """`(False, None)` is the answer of `_focused_read_conn` when the owner's client cannot be imported."""
    mod = seat.surface if route == "prompt" else seat.tripwire
    seat.mp.setattr(mod, "_focused_read_conn", lambda: (False, None))
    if route == "prompt":
        seat.mp.setattr(mod, "_owner_active", lambda: True)
    assert seat.shown(route) == [X]
    assert seat.shown(route) == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("source,why", [(_made_after_start, "created"), (_pinned, "focused")],
                         ids=["created", "focused"])
def test_the_probe_ledger_still_names_the_source_of_a_node_that_is_shown(seat, source, why, route):
    source(seat)
    seat.probe()
    assert seat.shown(route) == [X]
    assert [c["in_context_why"] for row in seat.ledger(route) for c in row["candidates"]] == [why]


def test_a_helpers_check_opens_no_store_and_no_marker(seat, monkeypatch):
    """The helper's three other sources are off: nothing of the parent is read for them."""
    asked = []
    for name in ("_focused_ids", "_last_summary_ids"):
        monkeypatch.setattr(_hooklib, name, lambda *a, _n=name, **kw: asked.append(_n) or (set(), True))
    seat.marker(count=1, summary=[X])
    assert seat.shown("prompt", agent="h1") == [X]
    assert asked == []


# ---------------------------------------------------------------- 5: the probe ledger

@pytest.mark.parametrize("route", ROUTES)
def test_cell5_a_helpers_ledger_row_does_not_silence_the_parent(seat, route):
    seat.probe()
    assert seat.shown(route, agent="h1") == [X]
    assert [r["agent_id"] for r in seat.ledger(route)] == ["h1"]
    seat.forget_records()  # only the ledger can speak now
    assert seat.shown(route) == [X]
    assert "agent_id" not in seat.ledger(route)[-1]


@pytest.mark.parametrize("route", ROUTES)
def test_cell5_a_helper_takes_the_ledger_rows_of_its_own_and_no_other(seat, route):
    seat.probe()
    assert seat.shown(route) == [X]
    assert seat.shown(route, agent="h1") == [X]
    seat.forget_records()
    assert seat.shown(route, agent="h2") == [X]
    assert seat.shown(route, agent="h1") == []
    assert seat.shown(route) == []  # the parent's own row, which has no agent_id


def test_cell5_the_row_of_a_helper_with_a_bad_id_counts_for_nobody(seat):
    seat.probe()
    assert seat.shown("prompt", agent="BAD/id") == [X]
    row = seat.ledger("prompt")[0]
    assert row["agent_id"] == "BAD/id"
    assert [c["in_context"] for c in row["candidates"]] == [None]
    assert seat.shown("prompt") == [X]


# ---------------------------------------------------------------- 6: two writers at the limit

LIMIT = 262144


def _append(node):
    _hooklib.append_shown_record("tool_recall", {"session_id": SID, "transcript_path": ""}, [node])


def test_cell6_two_writers_at_the_limit_lose_no_line(seat, monkeypatch):
    """Writer A is held just before it replaces the trimmed file, and writer B runs then."""
    row = json.dumps({"ts": 1, "route": "tool_recall", "compaction_count": 0, "ids": [nid(100)]}) + "\n"
    full = row * ((LIMIT - 8) // len(row))
    for path in (seat.home / "sessions" / (SID + ".shown.jsonl"),
                 seat.home / "state" / "minds" / SID / "main" / "shown.jsonl"):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(full)
    second = threading.Thread(target=_append, args=(nid(202),))
    real, pid = os.replace, os.getpid()
    # two writers are two processes: give each its own pid, as a temp file may be named by it
    monkeypatch.setattr(os, "getpid", lambda: pid + (threading.current_thread() is second))

    def held(src, dst, **kw):
        if str(dst).endswith("shown.jsonl") and second.ident is None:
            second.start()
            second.join(0.05)  # a writer with no lock is done in this time; a locked one is not
        return real(src, dst, **kw)

    monkeypatch.setattr(os, "replace", held)
    _append(nid(201))
    second.join(5)
    assert second.ident is not None and not second.is_alive()
    text = "".join(p.read_text() for p in seat.tmp.rglob("*shown.jsonl")
                   if p.stat().st_size < len(full))  # the file that the writers wrote
    assert nid(201) in text, "writer A's line is lost"
    assert nid(202) in text, "writer B's line is lost"


def _lock_of(seat):
    leaf = seat.home / "state" / "minds" / SID / "main"
    fd = os.open(leaf / "shown.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_a_writer_waits_for_a_lock_that_is_soon_let_go(seat):
    _append(nid(5))
    fd = _lock_of(seat)
    timer = threading.Timer(0.05, os.close, (fd,))
    timer.start()
    try:
        _append(nid(6))
    finally:
        timer.join()
    assert [r["ids"] for r in seat.record()] == [[nid(5)], [nid(6)]]


@pytest.mark.parametrize("route", ROUTES)
def test_a_held_lock_costs_the_row_after_a_short_wait_and_changes_no_output(seat, route):
    seat.config(exclusion=False)
    free = seat.fire(route)
    rows = seat.record()
    fd = _lock_of(seat)
    try:
        start = time.monotonic()
        held = seat.fire(route)
        took = time.monotonic() - start
    finally:
        os.close(fd)
    assert ID_RE.findall(held) == ID_RE.findall(free) == [X]
    assert seat.record() == rows
    assert _hooklib.SHOWN_RECORD_WAIT_SECONDS <= took < _hooklib.SHOWN_RECORD_WAIT_SECONDS + 1.0


# ---------------------------------------------------------------- 7: no usable mind

UNKNOWN = [{"sid": ""}, {"sid": "unknown"}, {"sid": "../escape"}, {"sid": "Upper"}, {"agent": "BAD/id"},
           {"agent": ""}, {"agent": "unknown"}]


@pytest.mark.parametrize("who", UNKNOWN, ids=lambda w: "%s-%s" % next(iter(w.items())))
def test_cell7_no_usable_mind_writes_no_file_and_drops_nothing(seat, who):
    seat.config(exclusion=False)
    off = seat.fire("prompt", **who)
    assert ID_RE.findall(off) == [X]
    seat.config(exclusion=True)
    seat.fires = 0  # the same prompt again
    assert seat.fire("prompt", **who) == off
    assert seat.records() == []
    assert not (seat.home / "state").exists()


def test_cell7_a_bad_helper_does_not_read_the_parents_record(seat):
    assert seat.shown("prompt") == [X]
    before = seat.records()
    assert seat.shown("prompt", agent="BAD/id") == [X]
    assert seat.records() == before


def test_cell7_an_agent_id_that_is_null_is_a_helper_nobody_can_name(seat):
    """The key is there, so it is a helper: neither its record nor its ledger row is the parent's."""
    routes = seat.home / "probe" / "mods-recall" / SID / "routes"
    routes.parent.mkdir(parents=True)
    assert seat.shown("prompt", agent_id=None) == [X]
    assert seat.records() == []
    rows = [json.loads(line) for path in routes.glob("*.jsonl") for line in path.read_text().splitlines()]
    assert [(r["shown"], r.get("agent_id", "no key")) for r in rows] == [([X], None)]
    assert seat.shown("prompt") == [X]  # that row does not count for the parent
    assert seat.shown("prompt", agent_id=None) == [X]  # and the parent's record not for the helper


def test_a_helper_keeps_its_own_record_when_the_owner_serves_the_reads(seat):
    seat.mp.setattr(seat.surface, "_owner_active", lambda: True)
    seat.mp.setattr(seat.surface, "_focused_read_conn", lambda: (True, None))
    assert seat.shown("prompt", agent="h1") == [X]
    assert seat.shown("prompt", agent="h1") == []
    assert seat.shown("prompt", agent="h2") == [X]


def test_cell7_a_payload_that_is_not_a_dict_writes_nothing(seat):
    for payload in (None, SID, [SID]):
        _hooklib.append_shown_record("tool_recall", payload, [X])
        assert _hooklib.build_exclusion_resolver(payload) is None
    assert seat.records() == []


# ---------------------------------------------------------------- 8: exclusion off

@pytest.mark.parametrize("route", ROUTES)
def test_cell8_with_exclusion_off_records_change_no_byte_of_the_output(seat, route):
    """Two runs from the same data folder, one with its records and one with none."""
    seat.config(exclusion=False)
    seat.shown(route)
    seat.shown(route, agent="h1")
    kept = seat.tmp / "kept"
    shutil.copytree(seat.home, kept)
    for agent in (None, "h1"):
        seat.fires = 2
        with_records = seat.fire(route, agent=agent)
        shutil.rmtree(seat.home)
        shutil.copytree(kept, seat.home)
        seat.forget_records()
        seat.fires = 2
        assert seat.fire(route, agent=agent) == with_records
        assert ID_RE.findall(with_records) == [X]
        shutil.rmtree(seat.home)
        shutil.copytree(kept, seat.home)


# ---------------------------------------------------------------- what is written, and where

@pytest.mark.parametrize("route", ROUTES)
def test_each_mind_has_its_own_record(seat, route):
    seat.marker(count=2)
    seat.shown(route)
    seat.answer = answer([nid(2)])
    seat.shown(route, agent="h1")
    name = {"prompt": "prompt_surface", "tool": "tool_recall"}[route]
    for agent, node in ((None, X), ("h1", nid(2))):
        rows = seat.record(agent)
        assert [sorted(r) for r in rows] == [["compaction_count", "ids", "route", "ts"]]
        assert (rows[0]["route"], rows[0]["compaction_count"], rows[0]["ids"]) == (name, 2, [node])
        assert rows[0]["ts"] > 10 ** 12


def test_a_fire_that_showed_nothing_writes_no_file(seat):
    _hooklib.append_shown_record("tool_recall", {"session_id": SID}, [])
    _hooklib.append_shown_record("tool_recall", {"session_id": SID}, [7, None])
    assert seat.records() == [] and not (seat.home / "state").exists()


def test_the_transcript_record_is_written_beside_the_shown_record(seat):
    """The hook asks `prepare` first, so cleanup can judge the folder by the transcript."""
    seat.shown("prompt", agent="h1", transcript_path=str(seat.tmp / (SID + ".jsonl")))
    path = seat.home / "state" / "minds" / SID / "helper-h1" / "transcript-path.json"
    assert json.loads(path.read_text())["path"].endswith("agent-h1.jsonl")


@pytest.mark.parametrize("route", ROUTES)
def test_the_old_record_is_neither_read_nor_touched(seat, route):
    old = seat.home / "sessions" / (SID + ".shown.jsonl")
    old.write_text(json.dumps({"ts": 1, "compaction_count": 0, "prompt_index": 0, "ids": [X]}) + "\n")
    before = old.read_bytes()
    assert seat.shown(route) == [X]
    assert old.read_bytes() == before


# ---------------------------------------------------------------- a failed read or write

def _record_is_a_folder(seat):
    (seat.home / "state" / "minds" / SID / "main" / "shown.jsonl").mkdir(parents=True, mode=0o700)


def _state_is_a_file(seat):
    (seat.home / "state").write_text("no folder")


def _module_is_unusable(seat):
    seat.mp.setitem(sys.modules, "engram_state", None)


# the in-turn recall itself needs the state folder and module, so only the prompt route runs the last two
@pytest.mark.parametrize("broken,route", [(_record_is_a_folder, "prompt"), (_record_is_a_folder, "tool"),
                                          (_state_is_a_file, "prompt"), (_module_is_unusable, "prompt")])
def test_a_failed_read_or_write_changes_nothing_that_is_printed(seat, broken, route):
    """Each broken run starts from the same data folder as the run that works."""
    kept = seat.tmp / "kept"
    shutil.copytree(seat.home, kept)

    def run(exclusion, breaker):
        shutil.rmtree(seat.home)
        shutil.copytree(kept, seat.home)
        seat.config(exclusion=exclusion)
        if breaker:
            breaker(seat)
        seat.fires = 0
        return seat.fire(route)

    clean = run(False, None)
    assert ID_RE.findall(clean) == [X]
    for exclusion in (False, True):
        assert run(exclusion, broken) == clean


def test_an_unusable_state_module_still_leaves_the_parents_ledger_row(seat):
    seat.probe()
    _module_is_unusable(seat)
    assert seat.shown("prompt") == [X]
    assert [r["shown"] for r in seat.ledger("prompt")] == [[X]]


def test_an_unreadable_record_is_unknown_and_a_missing_one_means_nothing_was_shown(seat):
    resolve = _hooklib.build_exclusion_resolver({"session_id": SID, "agent_id": "h1"})
    assert resolve(X, OLD) == (False, None)
    (seat.home / "state" / "minds" / SID / "helper-h1" / "shown.jsonl").mkdir(parents=True, mode=0o700)
    resolve = _hooklib.build_exclusion_resolver({"session_id": SID, "agent_id": "h1"})
    assert resolve(X, OLD) == (None, None)


def test_the_ledger_row_of_a_helper_says_what_the_helper_has_seen(seat):
    seat.probe()
    seat.marker(count=1, summary=[X])
    assert seat.shown("prompt", agent="h1") == [X]
    assert seat.shown("prompt", agent="h1") == []
    assert [c["in_context_why"] for row in seat.ledger("prompt") for c in row["candidates"]] == [None, "shown"]


def test_the_hook_library_loads_and_appends_without_the_state_module(seat):
    """Imported when first needed, and a failure to import it raises nothing."""
    _module_is_unusable(seat)
    spec = importlib.util.spec_from_file_location("hooklib_bare_%s" % seat.tmp.name, HOOK_DIR / "_hooklib.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.append_shown_record("tool_recall", {"session_id": SID}, [X])
    assert mod.build_exclusion_resolver({"session_id": SID}) is None
    assert seat.records() == []


# ---------------------------------------------------------------- one case for each claim of the text

def _record_file(seat, agent=None):
    leaf = seat.home / "state" / "minds" / SID / ("main" if agent is None else "helper-" + agent)
    leaf.mkdir(parents=True, exist_ok=True, mode=0o700)
    return leaf / "shown.jsonl"


def test_an_id_shown_twice_in_one_fire_is_kept_once(seat):
    _hooklib.append_shown_record("tool_recall", {"session_id": SID}, [X, nid(2), X])
    assert [r["ids"] for r in seat.record()] == [[X, nid(2)]]


def test_a_row_or_an_id_of_the_wrong_kind_is_skipped_and_the_rest_counts(seat):
    _record_file(seat).write_text('7\n["a"]\nnot json\n' + json.dumps({"ids": "text"}) + "\n"
                                  + json.dumps({"ids": [["list"], 7, X]}) + "\n")
    assert _hooklib._shown_record_ids(SID) == ({X}, True)


def test_a_session_that_names_no_mind_has_an_empty_record_not_an_unknown_one(seat):
    """No row is ever written for it, so the probe line can say `false`."""
    assert _hooklib._shown_record_ids("Upper") == (set(), True)


def test_a_helpers_unreadable_ledger_is_unknown(seat):
    routes = seat.home / "probe" / "mods-recall" / SID / "routes"
    (routes / "tool_recall.jsonl").mkdir(parents=True)
    resolve = _hooklib.make_in_context_resolver(SID, routes, agent_id="h1")
    assert resolve(X, OLD) == (None, None)


def test_a_helper_counts_its_ledger_rows_of_every_window(seat):
    seat.probe()
    seat.marker(count=1)
    assert seat.shown("prompt", agent="h1") == [X]
    seat.forget_records()
    seat.marker(count=2)
    assert seat.shown("prompt", agent="h1") == []


def test_a_record_below_the_limit_loses_no_row(seat):
    row = json.dumps({"ts": 1, "route": "tool_recall", "compaction_count": 0, "ids": [nid(100)]}) + "\n"
    count = (LIMIT - 1024) // len(row)
    _record_file(seat).write_text(row * count)
    _append(X)
    assert len(seat.record()) == count + 1


def test_a_compaction_keeps_the_record(seat):
    """The rows carry the window, so the main agent needs no clearing; a helper needs its rows."""
    import engram_state
    _append(X)
    engram_state.StateStore(seat.home).on_compact(engram_state.Mind(SID))
    assert [r["ids"] for r in seat.record()] == [[X]]


# ---------------------------------------------------------------- the line "starts empty" after a recall hook ran

def _start(seat, source, path):
    """What the SessionStart state hook prints, run as its own process on this seat's data."""
    env = {k: v for k, v in os.environ.items() if k not in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    assert env["ENGRAM_HOME"] == str(seat.home)
    done = subprocess.run([sys.executable, str(HOOK_DIR / "engram-state-start-hook.py")],
                          input=json.dumps({"session_id": SID, "transcript_path": path, "source": source}),
                          capture_output=True, text=True, env=env, cwd=str(seat.tmp), timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("exclusion", [False, True], ids=["exclusion-off", "exclusion-on"])
@pytest.mark.parametrize("source", ["compact", "resume"])
@pytest.mark.parametrize("before, agent, named, told", [
    (None, None, True, True),       # no hook of this version ran in the session
    (None, None, False, True),
    ("prompt", None, True, False),  # shown a node: the prompt hook wrote the transcript record
    ("prompt", None, False, True),  # shown a node, but there was no path to record
    ("prompt", "h1", True, True),   # only a helper was shown one
    ("tool", None, True, False),    # a hint search leaves the hint memory, with a path or without
    ("tool", None, False, False),
    ("tool", "h1", True, True),
])
@pytest.mark.parametrize("removed", [False, True], ids=["", "folder-removed-before"])
def test_when_a_session_is_told_that_it_starts_empty(seat, removed, before, agent, named, told, source, exclusion):
    """The release text says when the line comes. The session has no state of this version before the
    recall hook runs, or cleanup removed its folder; then one recall hook runs, then the start hook."""
    seat.config(exclusion=exclusion)
    path = str(seat.tmp / "t.jsonl") if named else ""
    main = seat.home / "state" / "minds" / SID / "main"
    if removed:
        seat.fire("tool", transcript_path=path)
        assert (main / "in-turn-recall.json").exists()
        shutil.rmtree(main.parent)
    if before:
        assert seat.shown(before, agent=agent, transcript_path=path) == [X]
        own = main if agent is None else main.parent / ("helper-" + agent)
        assert (own / "shown.jsonl").exists()
        assert (own / "in-turn-recall.json").exists() == (before == "tool")
    out = _start(seat, source, path)
    assert ("it starts empty" in out) == told
    assert told or out == ""


@pytest.mark.parametrize("named", [True, False], ids=["path", "no-path"])
@pytest.mark.parametrize("later", ["compact", "resume"])
@pytest.mark.parametrize("first", ["startup", "clear", "fork", "resume", "compact"])
def test_a_session_start_that_names_a_transcript_ends_the_line(seat, first, later, named):
    """The start hook writes the transcript record itself, so with a path the line comes at most once
    and never to a session that started with this version. Without a path nothing records a start: the
    line comes at each resume and compaction, until a hint search leaves the hint memory."""
    path = str(seat.tmp / "t.jsonl") if named else ""
    told = lambda out: "it starts empty" in out  # noqa: E731
    assert told(_start(seat, first, path)) == (first in ("resume", "compact"))
    assert told(_start(seat, later, path)) == (not named)
    assert told(_start(seat, later, path)) == (not named)
    seat.fire("tool", transcript_path=path)
    assert not told(_start(seat, later, path))


@pytest.mark.parametrize("later", ["compact", "resume"])
@pytest.mark.parametrize("first", ["startup", "clear", "fork", "resume", "compact"])
def test_the_line_comes_again_after_cleanup_removed_the_folder(seat, first, later):
    """A session that this version recorded at its start and whose folder is gone really lost its state."""
    path = str(seat.tmp / "t.jsonl")
    _start(seat, first, path)
    folder = seat.home / "state" / "minds" / SID
    assert (folder / "main" / "transcript-path.json").exists()
    shutil.rmtree(folder)
    assert "it starts empty" in _start(seat, later, path)
    assert _start(seat, later, path) == ""
