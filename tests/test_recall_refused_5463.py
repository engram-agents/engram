"""A refused recall is never shown as "nothing matched" (#5463).

The recall daemon used to wrap whatever `engram_surface` returned as `{"status": "ok", ...}`, so a typed refusal
(`rejected` / `unavailable`) or an `{"error": ...}` reply reached both socket-reading hooks as an answer with no
matches. `_hooklib.read_daemon_reply` is now the one rule. The cells drive the real daemon `handle_client`, the real
hooks and, for the typed refusals, the server's own reply builders.
"""

from __future__ import annotations

import ast
import contextlib
import functools
import importlib.util
import io
import json
import os
import signal
import socket
import sys
import threading
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from _short_socket import short_socket_path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ENGRAM = PROJECT_ROOT / "src" / "engram"
HOOKS = SRC_ENGRAM / "hooks" / "claude"
SURFACE_PATH = HOOKS / "engram-surface-hook.py"
TRIPWIRE_PATH = HOOKS / "engram-lesson-tripwire-hook.py"
DAEMON_PATH = HOOKS / "engram-surface-daemon.py"

# #4029: in-process hook loads run inside this window (sys.path / sys.modules restored).
pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

NOT_EMPTY = "does NOT mean the graph has nothing on it"
PROMPT = "zebrafish5463 how do we rank recall?"
SESSION = "sess-5463"


# ---------------------------------------------------------------- loading ---

@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "engram"
    h.mkdir()
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    if str(HOOKS) not in sys.path:
        monkeypatch.syspath_prepend(str(HOOKS))
    return h


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _hooklib():
    return _load(HOOKS / "_hooklib.py", "hooklib_5463")


# ---------------------------------------------------------------- the refusals ---

@functools.lru_cache(maxsize=None)
def _replies() -> dict:
    """The refusals as the server and the client make them (the typed two by the server's own builders)."""
    import server  # function-local: tests/IMPORT_RUBRIC.md
    return {
        "rejected": server._tool_read_rejected(
            "engram_surface", "deadline_exceeded", "the owner waited too long for its read lock", "try again"),
        "unavailable": server._tool_read_unavailable(
            "engram_surface", "no_socket", "nothing is listening", ["wait"], ["start the owner"]),
        "error": json.dumps({"error": "Tool execution error: boom"}),
    }


def _reply(kind: str) -> dict:
    return json.loads(_replies()[kind])


KINDS = ("rejected", "unavailable", "error")
REASONS = {"rejected": "deadline_exceeded", "unavailable": "no_socket", "error": "error"}


# ---------------------------------------------------------------- 1. the rule ---

def _answer_with(result):
    return {"status": "ok", "result": result}


@pytest.mark.parametrize("result", [
    {"match_count": 1, "matched_ids": ["ob_1"]},
    {},
    {"match_count": 0, "vector_index": "unavailable"},
])
def test_an_answer_passes_unchanged(home, result):
    got, refusal = _hooklib().read_daemon_reply(_answer_with(result))
    assert got is result and refusal is None


@pytest.mark.parametrize("response, kind, reason", [
    (_answer_with({"status": "rejected", "reason": "deadline_exceeded", "error": "e", "detail": "d"}),
     "rejected", "deadline_exceeded"),
    (_answer_with({"status": "unavailable", "reason": "no_socket", "error": "e", "detail": "d"}),
     "unavailable", "no_socket"),
    (_answer_with({"error": "bad payload"}), "error", "error"),
    ({"status": "refused", "kind": "rejected", "reason": "deadline_exceeded", "detail": "d"},
     "rejected", "deadline_exceeded"),
    ({"status": "refused", "kind": "error", "reason": "error", "detail": "d"}, "error", "error"),
    ({"status": "refused"}, "error", "error"),
    (["a", "list"], "error", "error"),
    (None, "error", "error"),
    (7, "error", "error"),
    ("text", "error", "error"),
    ({}, "error", "error"),
    ({"status": "something_new"}, "error", "error"),
    ({"status": ["unhashable"]}, "error", "error"),
    ({"status": "ok"}, "error", "error"),
    (_answer_with(["a", "list"]), "error", "error"),
    (_answer_with(None), "error", "error"),
])
def test_everything_else_is_a_refusal(home, response, kind, reason):
    got, refusal = _hooklib().read_daemon_reply(response)
    assert got is None
    assert (refusal.kind, refusal.reason) == (kind, reason)


def test_the_daemons_own_exception_reply_is_neither(home):
    assert _hooklib().read_daemon_reply({"status": "error", "message": "boom"}) == (None, None)


def test_detail_is_one_bounded_line_and_reason_is_a_short_token(home):
    lib = _hooklib()
    detail = ("line one\nline two\r\t\x00\x1b\u2028" + "y" * 5000)
    for response in (
        _answer_with({"status": "rejected", "reason": "a b\n" + "r" * 500, "detail": detail}),
        {"status": "refused", "kind": "rejected", "reason": "a b\n" + "r" * 500, "detail": detail},
        _answer_with({"error": detail}),
    ):
        _, refusal = lib.read_daemon_reply(response)
        assert len(refusal.detail) == 200
        assert refusal.detail.isprintable()
        assert refusal.detail.startswith("line one line two")
        assert len(refusal.reason) <= 60 and not any(c.isspace() for c in refusal.reason)
    _, refusal = lib.read_daemon_reply(_answer_with({"status": "rejected", "reason": 9, "detail": {"x": 1}}))
    assert refusal.reason and refusal.detail == ""
    with pytest.raises(AttributeError):
        refusal.kind = "other"


# ---------------------------------------------------------------- 2. the daemon ---

class _Client:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def call(self, tool, args):
        self.calls.append((tool, args))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _daemon(reply):
    mod = _load(DAEMON_PATH, "daemon_5463")
    mod._client = _Client(reply)
    return mod


def _daemon_bytes(daemon, request: dict) -> bytes:
    ours, theirs = socket.socketpair()
    with ours:
        ours.sendall((json.dumps(request) + "\n").encode("utf-8"))
        daemon.handle_client(theirs, None)
        ours.settimeout(5)
        data = b""
        while True:
            chunk = ours.recv(8192)
            if not chunk:
                return data
            data += chunk


@pytest.mark.parametrize("kind", KINDS)
def test_daemon_sends_a_refusal_as_refused(home, kind):
    reply = _reply(kind)
    sent = _daemon_bytes(_daemon(reply), {"query": "q"})
    assert sent.endswith(b"\n")
    body = json.loads(sent)
    assert set(body) == {"status", "kind", "reason", "detail"}
    assert (body["status"], body["kind"], body["reason"]) == ("refused", kind, REASONS[kind])


def test_daemon_bytes_of_an_answer_and_of_its_own_exception_are_unchanged(home):
    answer = {"match_count": 0, "matched_ids": []}
    assert _daemon_bytes(_daemon(answer), {"query": "q"}) == (
        json.dumps({"status": "ok", "result": answer}) + "\n").encode("utf-8")
    assert _daemon_bytes(_daemon(RuntimeError("boom")), {"query": "q"}) == (
        json.dumps({"status": "error", "message": "boom"}) + "\n").encode("utf-8")
    assert _daemon_bytes(_daemon(None), {"query": ""}) == (
        json.dumps({"status": "ok", "result": {}}) + "\n").encode("utf-8")


class _ReachedBind(Exception):
    pass


@pytest.mark.parametrize("kind", KINDS + (None,))
def test_a_refused_warm_up_prints_one_line_and_the_daemon_starts(home, monkeypatch, capsys, kind):
    daemon = _load(DAEMON_PATH, "daemon_5463_warm")
    reply = _reply(kind) if kind else {"match_count": 0}
    fake = types.ModuleType("engram_client")
    fake.EngramClient = lambda: _Client(reply)
    monkeypatch.setitem(sys.modules, "engram_client", fake)
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    monkeypatch.setattr(daemon, "idle_watchdog", lambda *a: None)
    monkeypatch.setattr(daemon, "_indexer_loop", lambda *a: None)

    def stop(path):
        raise _ReachedBind()

    monkeypatch.setattr(daemon, "_bind_server_socket", stop)
    try:
        with pytest.raises(_ReachedBind):
            daemon.main()
    finally:
        if daemon._lock_fd is not None:
            os.close(daemon._lock_fd)
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "warm-up" in ln]
    if kind is None:
        assert lines == []
    else:
        assert len(lines) == 1
        assert kind in lines[0] and REASONS[kind] in lines[0]


# ---------------------------------------------------------------- the two together ---

@contextlib.contextmanager
def _serving(handle):
    """A real AF_UNIX listener; `handle(conn)` answers each connection. Yields the socket path."""
    with short_socket_path() as path:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(4)
        server.settimeout(0.05)
        stop = threading.Event()

        def run():
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                conn.settimeout(5)
                handle(conn)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            yield str(path)
        finally:
            stop.set()
            thread.join(5)
            server.close()


def _real_daemon(reply):
    daemon = _daemon(reply)
    return lambda conn: daemon.handle_client(conn, None)


def _sends(body: dict):
    """A stand-in (old) daemon: read the request, send `body`."""
    def handle(conn):
        with conn:
            conn.recv(65536)
            conn.sendall((json.dumps(body) + "\n").encode("utf-8"))
    return handle


class _Run:
    """One main() of the real prompt hook, with spies on the relaunch, the fallback, telemetry and ledger."""

    def __init__(self, monkeypatch, sock, *, fallback=None, config=None, home=None, real_fallback=False,
                 prompt=PROMPT):
        if config is not None:
            (home / "config.json").write_text(json.dumps(config))
        self.relaunches, self.fallbacks, self.events, self.ledger = [], [], [], []
        run = self

        class _Emitter:
            @classmethod
            def init(cls, **kw):
                return cls()

            def emit(self, *, event_type, data, **kw):
                run.events.append((event_type, data))
                return "id"

        emitter = types.ModuleType("engram_log_emitter")
        emitter.Emitter = _Emitter
        monkeypatch.setitem(sys.modules, "engram_log_emitter", emitter)
        mod = _load(SURFACE_PATH, "surface_5463")
        mod.SOCKET_PATH = sock
        monkeypatch.setattr(mod, "_spawn_daemon_relaunch", lambda script: run.relaunches.append(script))
        monkeypatch.setattr(mod, "detect_harness", lambda: "claude-code")
        monkeypatch.setattr(mod, "write_route_ledger", lambda *a, **kw: run.ledger.append(kw))
        real = mod.query_fts_fallback

        def spy(query, *a, **kw):
            run.fallbacks.append(query)
            return real(query) if real_fallback else fallback

        monkeypatch.setattr(mod, "query_fts_fallback", spy)
        out, err = io.StringIO(), io.StringIO()
        stdin = json.dumps({"prompt": prompt, "session_id": SESSION, "transcript_path": ""})
        with patch.object(sys, "stdin", io.StringIO(stdin)), patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                mod.main()
            except SystemExit as exc:
                assert not exc.code
        self.stdout = out.getvalue()
        body = json.loads(self.stdout)
        self.context = body.get("hookSpecificOutput", {}).get("additionalContext", "")

    def refusal_lines(self):
        return [ln for ln in self.context.splitlines() if NOT_EMPTY in ln]

    def fire_data(self):
        found = [d for t, d in self.events if t == "engram.surface.fire"]
        assert len(found) == 1
        return found[0]


def _assert_refusal_line(run, kind):
    lines = run.refusal_lines()
    assert len(lines) == 1, run.context
    line = lines[0]
    verb = "failed" if kind == "error" else "refused"
    assert f"recall {verb} for this prompt" in line.replace("was ", "")
    assert ("refused" in line) == (kind != "error")
    assert REASONS[kind] in line and "engram_query" in line and "do not relaunch" in line
    assert len(line) <= 400 and "zebrafish5463" not in line
    for absent in ("did not answer this prompt", "warming up", "surface daemon offline", "[ENGRAM Recall"):
        assert absent not in run.context
    assert run.relaunches == []


@pytest.mark.parametrize("kind", KINDS)
def test_real_daemon_and_real_hook(home, monkeypatch, kind):
    with _serving(_real_daemon(_reply(kind))) as sock:
        run = _Run(monkeypatch, sock)
    _assert_refusal_line(run, kind)
    assert run.fallbacks == ([PROMPT] if kind == "error" else [])
    data = run.fire_data()
    assert data["recall_refused"] == f"{kind}:{REASONS[kind]}"
    assert data["matched_ids"] == [] and data["matched_ids_count"] == 0
    assert data["daemon_returned_none"] is False
    assert data["fallback_to_fts"] is (kind == "error")
    assert [kw["source"] for kw in run.ledger] == ["fallback" if kind == "error" else "refused"]


@pytest.mark.parametrize("kind", KINDS)
def test_old_daemon_that_wraps_the_refusal_as_ok(home, monkeypatch, kind):
    with _serving(_sends({"status": "ok", "result": _reply(kind)})) as sock:
        run = _Run(monkeypatch, sock)
    _assert_refusal_line(run, kind)


# ---------------------------------------------------------------- 6. controls ---

@pytest.mark.parametrize("answer", [{}, {"match_count": 0, "matched_ids": []}])
def test_a_true_empty_answer_prints_no_line(home, monkeypatch, answer):
    with _serving(_real_daemon(answer)) as sock:
        run = _Run(monkeypatch, sock)
    assert run.refusal_lines() == [] and run.relaunches == [] and run.fallbacks == []
    assert "did not answer this prompt" not in run.context
    data = run.fire_data()
    assert set(data) == {"prompt_len_chars", "matched_ids", "matched_ids_count", "daemon_latency_ms",
                         "fallback_to_fts", "daemon_returned_none"}
    assert data["fallback_to_fts"] is False and data["daemon_returned_none"] is False
    assert [kw["source"] for kw in run.ledger] == ["daemon"]


@pytest.mark.parametrize("how", ["daemon_exception", "dead_socket"])
def test_no_answer_behaves_as_before(home, monkeypatch, how):
    if how == "dead_socket":
        run = _Run(monkeypatch, str(home / "no-such.sock"))
    else:
        with _serving(_real_daemon(RuntimeError("boom"))) as sock:
            run = _Run(monkeypatch, sock)
    assert run.refusal_lines() == []
    assert "did not answer this prompt" in run.context
    assert len(run.relaunches) == 1 and run.fallbacks == [PROMPT]
    data = run.fire_data()
    assert "recall_refused" not in data
    assert data["fallback_to_fts"] is True and data["daemon_returned_none"] is True
    assert [kw["source"] for kw in run.ledger] == ["fallback"]


# ---------------------------------------------------------------- 7. the fallback ---

OWNER_ON = {"engramd": {"surface_reads_via_owner": True}}
FALLBACK_ANSWER = {
    "match_count": 1, "matched_ids": ["ob_1"], "special_nodes": [], "age": {}, "issues": {},
    "matched_meta": [{"id": "ob_1", "type": "observation", "recall_keywords": ["kw"]}],
    "top_claims": [{"id": "ob_1", "type": "observation", "claim": "c", "confidence": 0.85,
                    "recall_summary": "fallback5463 summary", "recall_keywords": ["kw"], "created_ago": "5d"}],
}


@pytest.mark.parametrize("kind", ["rejected", "unavailable"])
@pytest.mark.parametrize("config", [None, OWNER_ON])
def test_no_fallback_after_the_server_refused_the_read(home, monkeypatch, kind, config):
    with _serving(_real_daemon(_reply(kind))) as sock:
        run = _Run(monkeypatch, sock, fallback=FALLBACK_ANSWER, config=config, home=home)
    assert run.fallbacks == []
    assert "fallback5463" not in run.context and len(run.refusal_lines()) == 1


def test_error_takes_the_fallback_with_the_owner_flag_off(home, monkeypatch):
    with _serving(_real_daemon(_reply("error"))) as sock:
        run = _Run(monkeypatch, sock, fallback=FALLBACK_ANSWER)
    assert run.fallbacks == [PROMPT]
    assert "fallback5463" in run.context and len(run.refusal_lines()) == 1
    assert run.relaunches == []
    data = run.fire_data()
    assert data["fallback_to_fts"] is True and data["matched_ids"] == ["ob_1"]


def test_error_takes_no_fallback_with_the_owner_flag_on(home, monkeypatch):
    with _serving(_real_daemon(_reply("error"))) as sock:
        run = _Run(monkeypatch, sock, fallback=FALLBACK_ANSWER, config=OWNER_ON, home=home)
    assert run.fallbacks == []
    assert "fallback5463" not in run.context and len(run.refusal_lines()) == 1
    assert run.fire_data()["fallback_to_fts"] is False


@pytest.mark.parametrize("kind", KINDS)
def test_a_fallback_that_is_itself_refused_shows_nothing(home, monkeypatch, kind):
    fake = types.ModuleType("engram_client")
    fake.EngramClient = lambda **kw: _Client(_reply(kind))
    monkeypatch.setitem(sys.modules, "engram_client", fake)
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")  # query_fts_fallback sets it; restored here
    with _serving(_real_daemon(_reply("error"))) as sock:
        run = _Run(monkeypatch, sock, real_fallback=True)
    assert run.fallbacks == [PROMPT]
    assert "[ENGRAM Recall" not in run.context and len(run.refusal_lines()) == 1
    assert run.fire_data()["matched_ids"] == []
    mod = _load(SURFACE_PATH, "surface_5463_fts")
    assert mod.query_fts_fallback("q") is None


# ---------------------------------------------------------------- 8. the tool-time hook ---

def _tripwire(home, monkeypatch, sock):
    (home / "config.json").write_text(json.dumps(
        {"auto_surface": {"in_turn_recall": {"enabled": True, "min_idf": 1.0, "cooldown_seconds": 0}}}))
    (home / "knowledge.db").write_bytes(b"")
    idf = types.ModuleType("engram_idf")
    idf.extract_keywords = lambda conn, text, **kw: [("replay5463", 9.0)]
    idf.STOPWORDS = frozenset()
    idf.JUNK_STOPLIST = frozenset()
    monkeypatch.setitem(sys.modules, "engram_idf", idf)
    mod = _load(TRIPWIRE_PATH, "tripwire_5463")
    mod.SOCKET_PATH = sock
    return mod


PAYLOAD = {"session_id": SESSION, "transcript_path": "", "tool_name": "Bash",
           "tool_input": {"command": "replay5463"}}


def _outcomes(mod):
    path = Path(mod.LEDGER_PATH)
    return [json.loads(x)["outcome"] for x in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("shape", ["new_daemon", "old_daemon"])
def test_tool_hook_shows_nothing_and_names_the_refusal(home, monkeypatch, kind, shape):
    handle = (_real_daemon(_reply(kind)) if shape == "new_daemon"
              else _sends({"status": "ok", "result": _reply(kind)}))
    with _serving(handle) as sock:
        mod = _tripwire(home, monkeypatch, sock)
        assert mod.check_in_turn_recall("replay5463", PAYLOAD) == ""
        assert _outcomes(mod) == ["daemon_refused"]
        # the novelty budget is spent as for a missing answer: the same terms do not fire again
        assert mod.check_in_turn_recall("replay5463", PAYLOAD) == ""
        assert _outcomes(mod) == ["daemon_refused"]


@pytest.mark.parametrize("how", ["empty_answer", "daemon_exception", "dead_socket"])
def test_tool_hook_outcome_without_a_refusal_is_unchanged(home, monkeypatch, how):
    reply = RuntimeError("boom") if how == "daemon_exception" else {"match_count": 0}
    with _serving(_real_daemon(reply)) as sock:
        mod = _tripwire(home, monkeypatch, str(home / "no-such.sock") if how == "dead_socket" else sock)
        assert mod.check_in_turn_recall("replay5463", PAYLOAD) == ""
    assert _outcomes(mod) == ["no_matches"]


# ---------------------------------------------------------------- 9. the guard ---

def _reads_status(node) -> bool:
    for sub in ast.walk(node):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "get"
                and sub.args and isinstance(sub.args[0], ast.Constant) and sub.args[0].value == "status"):
            return True
        if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant) and sub.slice.value == "status":
            return True
    return False


@pytest.mark.parametrize("path", [SURFACE_PATH, TRIPWIRE_PATH], ids=lambda p: p.name)
def test_no_hook_compares_a_daemon_status_itself(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Compare) and _reads_status(n)]
    assert found == []
    assert any(isinstance(n, ast.Call) and getattr(n.func, "id", None) == "read_daemon_reply"
               for n in ast.walk(tree))
