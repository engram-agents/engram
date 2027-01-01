"""Cells for U4 of #5297, shape A: a second read connection for slow tools in the engramd owner.

The sixteen numbered cells are those of the design note (version 2), with their numbers in the test names; 16b is
the parent's amendment A1. The `c10`, `a4` and `a6` cells cover contract lines that have no numbered cell. The `x1`
and `x2` cells pin two properties of the lane locks: the light lock is freed by a failed call, and no lane lock
reaches across stores.

The names the cells rely on:
  * `engramd_owner._ToolReadLane` (name, conn, lent, vec_failed, lock, closed); the owner holds `_light` and `_heavy`;
  * `engramd_owner.MEASURED_LIGHT`, rows `_LightRow(tool, index, max_payload_bytes, fields, hold_s, store,
    measured_by, link)`; `LIGHT_HOLD_MAX_S`, `SURFACE_LOCK_WAIT_S`; `_hold_clock` on the owner;
  * refusals `read_lane_busy`, `vector_index_unavailable`, `read_lane_unavailable`; ping field `slow_light_holds`;
  * `engram_core.SEMANTIC_SEARCH_NO_INDEX_NOTE`; `engram_query.EMBEDDING_PATTERNS`.

No cell depends on a real time under 0.3 s: locks and clocks are stand-ins, and order is forced with events.
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import shutil
import socket
import sqlite3
import sys
import threading
import time

import pytest

from _owner_platform import requires_linux_owner
from _short_socket import short_socket_path
from test_engram_surface_hook_critical_warning import _load_hook_module
from test_in_turn_recall import _clean_stub_idf  # noqa: F401 -- autouse fixture the hook run below needs
from test_s3b_embedding_reads_5438 import (
    _SLOW_SQL, PATTERN, PATTERNS, QUERY, QUERY_TEXT, SRC, SURFACE, EmbedEnv, Tap, _ask_with_deadline,
    _break_vector_extension, normalise, pattern_payload, standin,
)
from test_semantic_search_failed_5453 import HOOK_LINE, NOTE, _hook_context

pytestmark = requires_linux_owner

ECHO = "recent_resolution_echo"
OQA = "open_question_answerable"
STALE = "stale_load_bearing"
ROW_QUERY_CHARS = 64_000
ROW_PAYLOAD_BYTES = 130_362
MARK = "zebra5297secret"


def _source_dict_keys(module: str, name: str) -> list:
    """The keys of the dict literal `name` in `module`, read from the source at collection time."""
    tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(getattr(t, "id", "") == name for t in targets):
            return [ast.literal_eval(k) for k in node.value.keys]
    raise AssertionError(f"{name} not found in {module}")


TOOL_READS = _source_dict_keys("engramd_owner.py", "TOOL_READ_METHODS")
# A payload each tool answers or refuses in its body; a tool added later gets "{}" and is still routed.
PAYLOADS = {
    QUERY: json.dumps({"query": QUERY_TEXT, "refresh_recall": False}),
    PATTERN: pattern_payload(STALE),
}


def light(**change) -> dict:
    """The payload of the one row, at ordinary size. A value of `...` drops the field."""
    payload = {"query": QUERY_TEXT, "top_k": 10, "semantic": True, "include_query_embedding": True}
    payload.update(change)
    return {k: v for k, v in payload.items() if v is not ...}


@pytest.fixture(scope="module")
def fx():
    env = EmbedEnv()
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def own_env():
    envs = []

    def make(**kw):
        envs.append(EmbedEnv(**kw))
        return envs[-1]

    try:
        yield make
    finally:
        for env in reversed(envs):
            env.close()


@pytest.fixture(autouse=True)
def _flag_absent_between_cells(request):
    if "fx" in request.fixturenames:
        env = request.getfixturevalue("fx")
        env.set_flag(False)
        env.model.encoded.clear()
    yield


class RecLock:
    """A stand-in for a lane's lock: records every timeout asked for. `held`: the acquire fails, at once or (with
    `sleep`) after the whole timeout."""

    def __init__(self, held: bool = False, sleep: bool = False):
        self.inner, self.timeouts, self.held, self.sleep = threading.Lock(), [], held, sleep

    def acquire(self, blocking=True, timeout=-1):
        self.timeouts.append(timeout)
        if self.held:
            if self.sleep:
                time.sleep(max(0.0, timeout))
            return False
        return self.inner.acquire(blocking, timeout)

    def release(self):
        self.inner.release()

    def locked(self):
        return self.held or self.inner.locked()


def lane_of(env, owner) -> str:
    """The lane whose lender the running body sees."""
    conn = env.core._get_db()
    for lane in (owner._light, owner._heavy):
        if lane.lent is not None and conn is lane.lent:
            return lane.name
    return "none"


def spy_bodies(env, owner, monkeypatch, stub=None) -> list:
    """Records (tool, lane) of every body that runs. `stub(tool, payload)` replaces the body's work."""
    tool_reads = sys.modules["engram_tool_reads"]
    seen = []
    real_run, real_embed = tool_reads.run_body, tool_reads.run_embedding_body

    def run_body(tool, *args):
        seen.append((tool, lane_of(env, owner)))
        return stub(tool, *args) if stub else real_run(tool, *args)

    def run_embedding_body(tool, payload_json):
        seen.append((tool, lane_of(env, owner)))
        return stub(tool, payload_json) if stub else real_embed(tool, payload_json)

    monkeypatch.setattr(tool_reads, "run_body", run_body)
    monkeypatch.setattr(tool_reads, "run_embedding_body", run_embedding_body)
    return seen


def _no_match(*_args):
    return json.dumps({"match_count": 0})


def surface(env, owner, payload, *texts, **ask) -> dict:
    """One surface request into the owner; `payload` is a dict or the raw string."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return env.ask(owner, SURFACE, raw, env.vectors(*texts))


def refused(reply: dict, reason: str) -> bool:
    return reply.get("status") == "rejected" and reply.get("reason") == reason and "result" not in reply


def body_of(reply: dict) -> dict:
    assert reply.get("status") == "ok", reply
    return json.loads(reply["result"])


def plant_missing_row(env, monkeypatch) -> None:
    row = env.eo.MEASURED_LIGHT[0]._replace(index="missing")
    monkeypatch.setattr(env.eo, "MEASURED_LIGHT", env.eo.MEASURED_LIGHT + (row,))


@contextlib.contextmanager
def running(target):
    """`target` on a thread; joined at the end. Yields the list its return value lands in."""
    out: list = []
    thread = threading.Thread(target=lambda: out.append(target()), daemon=True)
    thread.start()
    try:
        yield out
    finally:
        thread.join(timeout=30)
        assert not thread.is_alive(), "the thread did not end"


def blocking_body(monkeypatch, name: str):
    """Replace the S-3a body `name` by one that waits. -> (entered, release, calls)."""
    entered, release, calls = threading.Event(), threading.Event(), []

    def body(*_args):
        calls.append(1)
        entered.set()
        assert release.wait(30)
        return "{}"

    monkeypatch.setattr(sys.modules["engram_tool_reads"], name, body)
    return entered, release, calls


def direct_list(env, owner, seconds: float = 20.0) -> dict:
    return _ask_with_deadline(env, owner, "engram_list", {"payload_json": "{}"}, seconds)


# ===================================================================================================== 1


def test_cell_01_recall_is_answered_while_a_slow_body_runs_on_the_heavy_lane(fx, monkeypatch):
    """Wrong build: the heavy tool on the light lane."""
    with fx.owner() as o:
        entered, release, _ = blocking_body(monkeypatch, "engram_list")
        with running(lambda: direct_list(fx, o)) as slow:
            assert entered.wait(30)
            try:
                reply = surface(fx, o, light(), QUERY_TEXT)
                assert slow == [], "the slow body ended before recall was asked"
                assert body_of(reply)["match_count"] >= 1, reply
            finally:
                release.set()
    assert slow[0]["status"] == "ok", slow


# ===================================================================================================== 2


@pytest.mark.parametrize("tool", sorted(t for t in TOOL_READS if t != SURFACE))
def test_cell_02_every_tool_without_a_row_runs_on_the_heavy_lane(fx, monkeypatch, tool):
    """The set comes from TOOL_READ_METHODS. Wrong build: default light."""
    assert all(row.tool != tool for row in fx.eo.MEASURED_LIGHT), "a row was added: give this tool a cell of its own"
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=lambda *a: "{}")
        payload = PAYLOADS.get(tool, "{}")
        if tool in fx.eo.EMBEDDING_READ_METHODS:
            fx.ask(o, tool, payload, fx.vectors())
        else:
            params = {"payload_json": payload} if fx.eo.TOOL_READ_METHODS[tool] else {}
            _ask_with_deadline(fx, o, tool, params, 20.0)
        assert seen == [(tool, "heavy")]
        assert o._light.conn is None, "the light lane was opened for a tool without a row"


def _sized(extra_chars: int, ch: str) -> str:
    """A payload of the row's fields, exactly ROW_PAYLOAD_BYTES + `extra_chars` bytes, mostly `ch` escaped."""
    room = ROW_PAYLOAD_BYTES - len(json.dumps(light(query="")))
    width = len(json.dumps(ch)) - 2
    query = ch * (room // width) + "a" * (room % width + extra_chars)
    text = json.dumps(light(query=query))
    assert len(text.encode("utf-8")) == ROW_PAYLOAD_BYTES + extra_chars and len(query) < ROW_QUERY_CHARS
    return text


def _unescaped(chars: int, over: bool) -> str:
    """A payload written with `ensure_ascii=False` whose query is `chars` Chinese characters: under the byte limit
    when counted in characters, and over it in UTF-8 bytes iff `over`."""
    text = json.dumps(light(query="\u4e2d" * chars), ensure_ascii=False)
    assert chars < ROW_QUERY_CHARS and len(text) < ROW_PAYLOAD_BYTES
    assert (len(text.encode("utf-8")) > ROW_PAYLOAD_BYTES) is over
    return text


_RAW = json.dumps(light())
ROUTES = {
    "base": (light, "light"),
    "top_k_1": (lambda: light(top_k=1), "light"),
    "top_k_10": (lambda: light(top_k=10), "light"),
    "embed_query": (lambda: light(embed_query="x"), "light"),
    "query_at_limit": (lambda: light(query="a" * ROW_QUERY_CHARS), "light"),
    "query_over_limit": (lambda: light(query="a" * (ROW_QUERY_CHARS + 1)), "heavy"),
    "bytes_at_limit": (lambda: _sized(0, "é"), "light"),
    "bytes_over_limit": (lambda: _sized(1, "é"), "heavy"),
    "bytes_at_limit_beyond_bmp": (lambda: _sized(0, "\U0001F600"), "light"),
    "bytes_over_limit_beyond_bmp": (lambda: _sized(1, "\U0001F600"), "heavy"),
    "unescaped_over_byte_limit": (lambda: _unescaped(50_000, over=True), "heavy"),
    "unescaped_inside_byte_limit": (lambda: _unescaped(40_000, over=False), "light"),
    "top_k_11": (lambda: light(top_k=11), "heavy"),
    "top_k_0": (lambda: light(top_k=0), "heavy"),
    "top_k_negative": (lambda: light(top_k=-1), "heavy"),
    "top_k_bool": (lambda: light(top_k=True), "heavy"),
    "top_k_text": (lambda: light(top_k="5"), "heavy"),
    "top_k_float": (lambda: light(top_k=5.0), "heavy"),
    "top_k_nan": (lambda: light(top_k=float("nan")), "heavy"),
    "top_k_infinity": (lambda: light(top_k=float("inf")), "heavy"),
    "top_k_absent": (lambda: light(top_k=...), "heavy"),
    "query_number": (lambda: light(query=5), "heavy"),
    "query_absent": (lambda: light(query=...), "heavy"),
    "semantic_false": (lambda: light(semantic=False), "heavy"),
    "semantic_text": (lambda: light(semantic="true"), "heavy"),
    "semantic_one": (lambda: light(semantic=1), "heavy"),
    "semantic_absent": (lambda: light(semantic=...), "heavy"),
    "include_false": (lambda: light(include_query_embedding=False), "heavy"),
    "include_one": (lambda: light(include_query_embedding=1), "heavy"),
    "include_absent": (lambda: light(include_query_embedding=...), "heavy"),
    "embed_query_null": (lambda: light(embed_query=None), "heavy"),
    "embed_query_number": (lambda: light(embed_query=3), "heavy"),
    "unknown_field": (lambda: light(extra=1), "heavy"),
    "only_query": (lambda: {"query": QUERY_TEXT}, "heavy"),
    "key_twice": (lambda: _RAW[:-1] + ', "top_k": 10}', "heavy"),
    "not_an_object": (lambda: "[1]", "heavy"),
}


@pytest.mark.parametrize("case", sorted(ROUTES))
def test_cell_02_a_row_covers_a_call_only_inside_its_limits(fx, monkeypatch, case):
    """Wrong builds: route by tool name only; the limit on characters only; on bytes only; `<` for `<=`; bytes
    counted on the decoded text; bytes counted as characters."""
    make, lane = ROUTES[case]
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        reply = surface(fx, o, make())
    assert seen == [(SURFACE, lane)], (seen, reply)


def test_cell_02_a_payload_that_is_not_json_is_heavy_and_gets_the_bodys_own_error(fx, monkeypatch):
    direct = fx.tool_reads().engram_surface("not json")
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch)
        reply = surface(fx, o, "not json")
    assert seen == [(SURFACE, "heavy")] and reply == {"status": "ok", "result": direct}, (seen, reply)


@pytest.mark.usefixtures("isolate_hook_loads")
@pytest.mark.parametrize("chars,lane", [(40_000, "light"), (200_000, "light")])
def test_cell_02_the_hooks_own_payload_for_a_long_prompt(fx, monkeypatch, tmp_path, chars, lane):
    """The payload is made by the real `query_daemon`, the real daemon `handle_client` and the real client's `call`:
    it runs on light and is answered. Over the row's limits the daemon cuts the text first. Wrong builds: a limit
    taken from a short query; no cut."""
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    hook = _load_hook_module(str(tmp_path))
    path = SRC / "hooks" / "claude" / "engram-surface-daemon.py"
    spec = importlib.util.spec_from_file_location("surface_daemon_u4", path)
    daemon = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(daemon)
    import engram_client
    client = engram_client.EngramClient.__new__(engram_client.EngramClient)
    client._tools = {SURFACE: fx.srv.engram_surface}
    monkeypatch.setattr(daemon, "_client", client, raising=False)
    # The length is what this cell is about. Few words keep the body cheap, so the request deadline is not in play.
    head, tail = "amber basalt ", " cobalt dune"
    prompt = head + "." * (chars - len(head) - len(tail)) + tail
    fx.set_flag(True)
    with fx.owner() as o, short_socket_path() as sock:
        seen = spy_bodies(fx, o, monkeypatch)
        tap = Tap(o)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock))
        server.listen(1)
        monkeypatch.setattr(hook, "SOCKET_PATH", str(sock))
        with running(lambda: daemon.handle_client(server.accept()[0], None)):
            result = hook.query_daemon(prompt, embed_query="tail of the last answer\n\n" + prompt)
        server.close()
    sent = [r["params"]["payload_json"] for m, r, _ in tap.calls if m == SURFACE]
    assert len(sent) == 1 and json.loads(sent[0])["query"] == prompt[:ROW_QUERY_CHARS], tap.served
    assert seen == [(SURFACE, lane)], (seen, len(sent[0].encode()))
    assert isinstance(result, dict) and result.get("match_count", 0) >= 1, result


DEPTH = 100_000
UNPARSEABLE = {
    "digits": ('{"query": "amber", "pattern_name": "%s", "top_k": %s}' % (ECHO, "9" * 5_000), ValueError),
    "deep": ('{"query": "amber", "pattern_name": "%s", "top_k": %s}' % (ECHO, "[" * DEPTH + "]" * DEPTH),
             RecursionError),
}


@pytest.mark.parametrize("index", ["usable", "not_loaded"])
@pytest.mark.parametrize("tool", [SURFACE, QUERY, PATTERN])
@pytest.mark.parametrize("case", sorted(UNPARSEABLE))
def test_cell_02_a_payload_whose_parse_raises_gets_the_bodys_own_answer(fx, monkeypatch, case, tool, index):
    """The routing questions are asked outside the body's error guard: nothing of a failed parse may leave them,
    and each answers False, so no lost index refuses the call. Wrong builds: catch ValueError only; answer True
    when the parse raises."""
    payload, error = UNPARSEABLE[case]
    with pytest.raises(error):
        json.loads(payload)
    with fx.owner() as o:
        if index != "usable":
            _lose_index(fx, o, monkeypatch, index)
            # A reply cannot show the answer for engram_query, which is never refused: ask each question directly.
            question = {SURFACE: "surface_asks_semantic", QUERY: "query_asks_semantic",
                        PATTERN: "pattern_needs_index"}[tool]
            assert getattr(fx.tool_reads(), question)(payload) is False, question
        reply = fx.ask(o, tool, payload, fx.vectors())
        assert not o._light.lock.locked() and not o._heavy.lock.locked()
    assert refused(reply, "tool_read_body_failed"), reply
    assert reply["detail"].startswith(error.__name__ + ":"), reply
    text = json.dumps(reply)
    assert [w for w in ("99999", "[[[[", "Exceeds", "recursion") if w in text] == [], text


# ===================================================================================================== 3


def test_cell_03_every_row_is_complete_and_holds_at_most_half_a_second(fx):
    rows = fx.eo.MEASURED_LIGHT
    assert fx.eo.LIGHT_HOLD_MAX_S == 0.5 and isinstance(rows, tuple) and rows
    for row in rows:
        assert all(value not in (None, "", {}) for value in row), row
        assert 0 < row.hold_s <= fx.eo.LIGHT_HOLD_MAX_S, row
        assert row.index in ("usable", "missing") and row.max_payload_bytes > 0, row


def test_cell_03_the_one_row_is_the_measured_one(fx):
    (row,) = fx.eo.MEASURED_LIGHT
    assert (row.tool, row.index, row.max_payload_bytes, row.hold_s) == (SURFACE, "usable", ROW_PAYLOAD_BYTES, 0.434)
    assert set(row.fields) == {"query", "top_k", "semantic", "embed_query", "include_query_embedding"}
    assert row.fields["query"].max_chars == ROW_QUERY_CHARS, row
    assert "21,159" in row.store and "388,366,336" in row.store and "5297" in row.link, row
    assert "21,186" in row.store and "389,193,728" in row.store, row


def test_cell_03_a_row_over_the_bound_makes_nothing_light(fx, monkeypatch):
    row = fx.eo.MEASURED_LIGHT[0]._replace(hold_s=0.501)
    monkeypatch.setattr(fx.eo, "MEASURED_LIGHT", (row,))
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        surface(fx, o, light())
    assert seen == [(SURFACE, "heavy")]


# ===================================================================================================== 4


def test_cell_04_recall_waits_at_most_half_a_second_for_the_light_lock(fx, monkeypatch):
    """Wrong build: wait until the request deadline."""
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        o._light.lock = lock = RecLock(held=True)
        reply = surface(fx, o, light())
        assert refused(reply, "read_lane_busy") and reply["detail"] and reply["remedy"], reply
        assert seen == [] and lock.timeouts == [0.5], (seen, lock.timeouts)


def test_cell_04_recall_over_its_limits_waits_at_most_half_a_second_for_the_heavy_lock(fx, monkeypatch):
    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        o._heavy.lock = lock = RecLock(held=True)
        reply = surface(fx, o, light(top_k=11))
        assert refused(reply, "read_lane_busy") and seen == [], reply
        assert len(lock.timeouts) == 1 and 0 <= lock.timeouts[0] <= 0.5, lock.timeouts


def test_cell_04_recall_has_one_budget_over_both_lanes(fx, monkeypatch):
    """Recall's 0.5 s is ONE budget: what the wait for `light` took is gone for `heavy`. The owner's clock is driven
    (frozen, and moved 0.3 s by taking `light`'s lock), so no real time enters; the request deadline is computed
    from the same clock and stays 5 s ahead. Wrong build: 0.5 s for each lane."""
    now = [time.monotonic()]

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def monotonic(self):
            return now[0]

    class SlowToTake(RecLock):
        def acquire(self, blocking=True, timeout=-1):
            now[0] += 0.3
            return super().acquire(blocking, timeout)

    with fx.owner() as o:
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        o._light.lock = first = SlowToTake()
        o._heavy.lock = second = RecLock(held=True)
        with monkeypatch.context() as driven:
            driven.setattr(fx.eo, "time", Clock())
            reply = surface(fx, o, light(top_k=11))
        assert first.timeouts == [0.5] and not first.locked(), first.timeouts
        assert len(second.timeouts) == 1 and 0 < second.timeouts[0] <= 0.25, second.timeouts
        assert refused(reply, "read_lane_busy") and "heavy" in reply["detail"], reply
        assert seen == [], seen


def test_cell_04_the_remaining_time_bounds_the_wait_when_it_is_less(fx):
    with fx.owner() as o:
        o._light.lock = lock = RecLock(held=True)
        reply = _ask_with_deadline(
            fx, o, SURFACE, {"payload_json": json.dumps(light()), "vectors": fx.vectors()}, 0.4)
        assert refused(reply, "read_lane_busy"), reply
        assert len(lock.timeouts) == 1 and 0 < lock.timeouts[0] <= 0.4, lock.timeouts


@pytest.mark.parametrize("tool", sorted(t for t in TOOL_READS if t != SURFACE))
def test_cell_04_another_tool_keeps_the_request_deadline(fx, tool):
    """Only recall has the 0.5 s limit. Wrong build: `if name in ("engram_surface", "engram_query"):`."""
    params = {"payload_json": PAYLOADS.get(tool, "{}")} if fx.eo.TOOL_READ_METHODS[tool] else {}
    if tool in fx.eo.EMBEDDING_READ_METHODS:
        params["vectors"] = fx.vectors()
    with fx.owner() as o:
        o._heavy.lock = lock = RecLock(held=True)
        reply = _ask_with_deadline(fx, o, tool, params, 20.0)
        assert refused(reply, "deadline_exceeded"), reply
        assert len(lock.timeouts) == 1 and lock.timeouts[0] > 10, lock.timeouts


def test_cell_04_the_server_passes_the_refusal_on(fx):
    fx.set_flag(True)
    with fx.owner() as o:
        o._light.lock.acquire()
        try:
            reply = json.loads(fx.call(SURFACE, json.dumps(light())))
        finally:
            o._light.lock.release()
    assert reply.get("status") == "rejected" and reply.get("reason") == "read_lane_busy", reply
    assert "match_count" not in reply, reply


# ===================================================================================================== 5


def test_cell_05_a_second_heavy_call_is_refused_at_its_deadline_and_never_runs(fx, monkeypatch):
    with fx.owner() as o:
        entered, release, calls = blocking_body(monkeypatch, "engram_list")
        with running(lambda: direct_list(fx, o)):
            assert entered.wait(30)
            try:
                reply = direct_list(fx, o, 0.4)
            finally:
                release.set()
        assert refused(reply, "deadline_exceeded"), reply
        assert calls == [1], "the refused call ran its body"


# ===================================================================================================== 6


def _lose_index(env, owner, monkeypatch, how: str) -> None:
    if how == "not_loaded":
        _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    elif how == "no_table":
        conn = env.core._get_db()
        try:
            conn.execute("DROP TABLE vec_nodes")
            conn.commit()
        finally:
            conn.close()
    else:
        assert how == "flag_off"
        assert direct_list(env, owner).get("status") == "ok"  # the heavy lane is open before the flag goes
        env.ask(owner, PATTERN, pattern_payload(OQA), env.vectors())
        monkeypatch.setattr(env.core, "_VEC_BACKEND_AVAILABLE", False)


@pytest.mark.parametrize("how", ["not_loaded", "no_table", "flag_off"])
def test_cell_06_without_the_index_every_embedding_pattern_is_refused_before_any_search(own_env, monkeypatch, how):
    """Wrong build: test the load flag only."""
    env = own_env()
    with env.owner() as o:
        _lose_index(env, o, monkeypatch, how)
        searched = []
        real = env.core._semantic_search
        monkeypatch.setattr(env.core, "_semantic_search",
                            lambda *a, **k: searched.append(a[1]) or real(*a, **k))
        embedding = sorted(env.query_mod.EMBEDDING_PATTERNS)
        assert embedding
        for name in PATTERNS:
            for vectors in (env.vectors(), env.vectors(available=False)):
                reply = env.ask(o, PATTERN, pattern_payload(name), vectors)
                if name in embedding:
                    assert refused(reply, "vector_index_unavailable") and "texts" not in reply, (name, reply)
                else:
                    answer = body_of(reply)
                    assert "results" in answer and "vector_index" not in answer, (name, answer)
        assert searched == [], searched


@pytest.mark.parametrize("payload", [
    {"pattern_name": "no_such_pattern"}, {"pattern_name": OQA, "preset": "no_such_preset"},
    {"pattern_name": OQA, "bogus": 1}, {"pattern_name": OQA, "top_k_override": "5"}, {"pattern_name": [OQA]},
], ids=["name", "preset", "field", "override_type", "name_type"])
def test_cell_06_without_the_index_a_bad_payload_still_gets_the_bodys_own_answer(own_env, monkeypatch, payload):
    env = own_env()
    _lose_index(env, None, monkeypatch, "not_loaded")
    with env.owner() as o:
        reply = env.ask(o, PATTERN, json.dumps(payload), env.vectors())
    assert reply.get("reason") != "vector_index_unavailable", reply


def test_cell_06_the_named_set_is_the_patterns_that_call_the_embedder(fx, monkeypatch):
    real = fx.core._embedder.embed
    embed = set()
    for name in PATTERNS:
        asked = []
        with monkeypatch.context() as mp:
            mp.setattr(fx.core._embedder, "embed", lambda text, model: asked.append(text) or real(text, model))
            fx.call(PATTERN, pattern_payload(name))
        if asked:
            embed.add(name)
    assert embed and embed == set(fx.query_mod.EMBEDDING_PATTERNS), (sorted(embed), fx.query_mod.EMBEDDING_PATTERNS)


# ===================================================================================================== 7


@pytest.mark.parametrize("ending", ["deadline", "return", "exception", "write", "no_index", "cannot_open"])
def test_cell_07_the_heavy_lock_is_free_after_a_heavy_call(own_env, monkeypatch, ending):
    env = own_env()
    tool_reads = sys.modules["engram_tool_reads"]

    def body(*_args):
        if ending == "exception":
            raise ValueError("body")
        if ending == "write":
            env.core._get_db().execute("DELETE FROM nodes")
        if ending == "deadline":
            time.sleep(0.5)
            env.core._get_db().execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 100000000) "
                "SELECT count(*) FROM c").fetchall()
        return "{}"

    monkeypatch.setattr(tool_reads, "engram_list", body)
    reason = {"deadline": "deadline_exceeded", "exception": "tool_read_body_failed",
              "write": "tool_read_write_refused", "no_index": "vector_index_unavailable",
              "cannot_open": "read_lane_unavailable"}.get(ending)
    with env.owner() as o:
        if ending == "no_index":
            _lose_index(env, o, monkeypatch, "not_loaded")
            reply = env.ask(o, PATTERN, pattern_payload(OQA), env.vectors())
        else:
            if ending == "cannot_open":
                def broken(conn):
                    raise sqlite3.OperationalError("cannot open")
                monkeypatch.setattr(env.core.LentConnection, "for_read", broken)
            reply = direct_list(env, o, 0.3 if ending == "deadline" else 20.0)
        assert not o._heavy.lock.locked()
    if reason is None:
        assert reply.get("status") == "ok", reply
    else:
        assert refused(reply, reason), reply


# ===================================================================================================== 8


def test_cell_08_ping_and_the_identity_check_wait_on_no_lane_lock(fx):
    with fx.owner() as o:
        o._light.lock.acquire()
        o._heavy.lock.acquire()
        try:
            with running(lambda: fx.ec.read("ping", {}, timeout=10.0, socket_path=o.socket_path)) as out:
                pass
        finally:
            o._light.lock.release()
            o._heavy.lock.release()
    assert isinstance(out[0], fx.ec.Ok), out
    assert fx.core._owner_store_identity(out[0].result)[0] == "same", out[0].result


# ===================================================================================================== 9


def test_cell_09_a_heavy_lane_that_cannot_open_refuses_by_name_and_recall_still_answers(fx, monkeypatch):
    with fx.owner() as o:
        assert body_of(surface(fx, o, light(), QUERY_TEXT))["match_count"] >= 1  # light is open

        def broken(conn):
            raise sqlite3.OperationalError("cannot open")

        monkeypatch.setattr(fx.core.LentConnection, "for_read", broken)
        seen = spy_bodies(fx, o, monkeypatch)
        reply = direct_list(fx, o)
        assert refused(reply, "read_lane_unavailable") and "heavy" in reply["detail"], reply
        assert seen == [], "the heavy tool ran somewhere"
        assert body_of(surface(fx, o, light(), QUERY_TEXT))["match_count"] >= 1
        assert seen == [(SURFACE, "light")]


# ===================================================================================================== 10


@pytest.mark.parametrize("tool,lane", [(SURFACE, "light"), ("engram_list", "heavy")])
def test_cell_10_a_write_on_either_lane_is_refused_and_counted(fx, monkeypatch, tool, lane):
    def writing(*_args):
        fx.core._get_db().execute("DELETE FROM nodes")
        return "{}"

    before = fx.digest()
    with fx.owner() as o:
        monkeypatch.setattr(sys.modules["engram_tool_reads"], tool, writing)
        reply = surface(fx, o, light()) if tool == SURFACE else direct_list(fx, o)
        assert refused(reply, "tool_read_write_refused"), reply
        assert len(getattr(o, "_" + lane).lent.refused_writes) == 1
    assert fx.digest() == before


@pytest.mark.parametrize("failing", ["heavy", "light"])
def test_cell_10_a_failed_index_load_on_one_lane_changes_nothing_for_the_other(own_env, monkeypatch, failing):
    env = own_env()
    sqlite_vec = pytest.importorskip("sqlite_vec")
    with env.owner() as o:
        if failing == "light":
            with monkeypatch.context() as mp:
                _break_vector_extension(mp, env, sqlite_vec)
                assert refused(surface(env, o, light()), "vector_index_unavailable")
            answer = body_of(env.ask(o, PATTERN, pattern_payload(ECHO), env.vectors(
                *env.query_mod._texts_recent_resolution_echo(env.core._get_db()))))
            assert "results" in answer and "vector_index" not in answer, answer
            assert o._light.vec_failed is True and o._heavy.vec_failed is False
        else:
            assert "vector_index" not in body_of(surface(env, o, light(), QUERY_TEXT))
            _break_vector_extension(monkeypatch, env, sqlite_vec)
            assert refused(env.ask(o, PATTERN, pattern_payload(ECHO), env.vectors()), "vector_index_unavailable")
            assert "vector_index" not in body_of(surface(env, o, light(), QUERY_TEXT))
            assert o._heavy.vec_failed is True and o._light.vec_failed is False
        assert env.core._VEC_BACKEND_AVAILABLE is True


# ===================================================================================================== 11


@contextlib.contextmanager
def _parked(env):
    keep = env.eo._DISPLACED_CONNECTIONS_KEEPALIVE
    before = len(keep)
    try:
        yield lambda: keep[before:]
    finally:
        for conn in keep[before:]:
            with contextlib.suppress(Exception):
                conn.close()
        del keep[before:]


@pytest.mark.parametrize("held", [("light",), ("heavy",), ("light", "heavy")], ids=["light", "heavy", "both"])
def test_cell_11_shutdown_spends_one_budget_on_both_lanes(fx, monkeypatch, held):
    """Also when the first lane uses all of it. Wrong build: the whole budget for each lane."""
    budget = 0.6
    with fx.owner() as o, _parked(fx) as parked:
        assert direct_list(fx, o).get("status") == "ok"
        body_of(surface(fx, o, light(), QUERY_TEXT))
        conns = {name: getattr(o, "_" + name).conn for name in ("light", "heavy")}
        monkeypatch.setattr(fx.eo, "TOOL_READ_CLOSE_WAIT_S", budget)
        locks = {}
        for name in ("light", "heavy"):
            locks[name] = getattr(o, "_" + name).lock = RecLock(held=name in held, sleep=True)
        o._retire_tool_read_conn(park=False)
        first, second = locks["light"].timeouts[0], locks["heavy"].timeouts[0]
        assert 0 <= second <= budget and first <= budget, (first, second)
        if "light" in held:
            assert second <= 0.05, ("the second lane was given time the first had used", second)
        else:
            assert second >= budget - 0.05, second
        for name, conn in conns.items():
            if name in held:
                assert conn in parked(), name
                assert conn.execute("SELECT 1").fetchone()[0] == 1, name
            else:
                with pytest.raises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
        assert o._light.conn is None and o._heavy.conn is None and o._light.closed and o._heavy.closed


def test_cell_11_stop_with_a_body_running_on_each_lane_parks_both(own_env, monkeypatch):
    env = own_env()
    tool_reads = sys.modules["engram_tool_reads"]
    entered, release = threading.Semaphore(0), threading.Event()

    def body(*_args):
        entered.release()
        assert release.wait(30)
        return "{}"

    monkeypatch.setattr(env.eo, "TOOL_READ_CLOSE_WAIT_S", 0.3)
    monkeypatch.setattr(tool_reads, "engram_list", body)
    monkeypatch.setattr(tool_reads, "engram_surface", body)
    o = env.eo.EngramdOwner(env.home)
    o.start(install_signal_handlers=False)
    with _parked(env) as parked:
        with running(lambda: direct_list(env, o)), running(lambda: surface(env, o, light())):
            try:
                assert entered.acquire(timeout=30) and entered.acquire(timeout=30)
                conns = (o._light.conn, o._heavy.conn)
                o.stop()
                assert all(conn is not None and conn in parked() for conn in conns), parked()
            finally:
                release.set()


@pytest.mark.parametrize("retired", [False, True], ids=["open", "retired-after-the-first-check"])
def test_cell_11_the_pending_count_looks_at_the_lane_again_under_its_lock(fx, monkeypatch, retired):
    """The heavy lane is retired after the handler's first look and before its body runs. Wrong build: the body
    opens a connection nothing would close."""
    import engram_revision

    opened, walked = [], []
    with fx.owner() as o:
        real_run, real_open = o._run_client_read, o._tool_read_connection
        real_walk = engram_revision._cascade_pending_union

        def run_client_read(*args, **kwargs):
            if retired:
                o._retire_lane(o._heavy, False, 1.0)
            return real_run(*args, **kwargs)

        def tool_read_connection(core, lane):
            opened.append(lane.name)
            return real_open(core, lane)

        def walk(*args):
            walked.append(o._heavy.lock.locked())
            return real_walk(*args)

        monkeypatch.setattr(o, "_run_client_read", run_client_read)
        monkeypatch.setattr(o, "_tool_read_connection", tool_read_connection)
        monkeypatch.setattr(engram_revision, "_cascade_pending_union", walk)
        assert not o._heavy.closed and o._heavy.conn is None

        def ask(request_id: str) -> dict:
            return o._dispatch({
                "contract_version": fx.ec.CONTRACT_VERSION, "method": "cascade_unblock_pending_count",
                "params": {"targets": ["premise-that-is-not-there"]}, "request_id": request_id,
            }, time.monotonic() + 30)

        reply = ask("cell-11-count")
        if retired:
            assert refused(reply, "owner_stopping"), reply
            assert opened == [] and walked == [] and o._heavy.conn is None and o._heavy.lent is None
            assert not o._heavy.lock.locked()
            assert reply == ask("cell-11-count-after"), "not the answer the first look gives"
        else:
            assert reply == {"status": "ok", "result": {"remaining_pending": 0}}, reply
            assert opened == ["heavy"] and walked == [True] and o._heavy.conn is not None


def test_cell_11_a_displaced_stop_parks_both_lanes(own_env):
    """With both lanes open, a stop on a displaced store closes neither connection and keeps both, and no later
    request opens another. Wrong build: park the heavy lane and close the light one."""
    env = own_env()
    o = env.eo.EngramdOwner(env.home)
    o.start(install_signal_handlers=False)
    with _parked(env) as parked:
        try:
            body_of(surface(env, o, light(), QUERY_TEXT))
            assert direct_list(env, o).get("status") == "ok"
            conns = {"light": o._light.conn, "heavy": o._heavy.conn}
            assert all(conn is not None for conn in conns.values()), conns
            o._displaced = True
            o.stop()
            for name, conn in conns.items():
                assert conn in parked(), f"the {name} lane's connection was not parked"
                assert conn.execute("SELECT 1").fetchone()[0] == 1, f"a displaced stop closed the {name} lane"
            covered = {"payload_json": json.dumps(light()), "vectors": env.vectors(QUERY_TEXT)}
            for method, params in ((SURFACE, covered), ("engram_list_focused", {})):
                out = o._handle_tool_read(method, params, time.monotonic() + 5.0)
                assert refused(out, "owner_stopping"), (method, out)
            assert o._light.conn is None and o._heavy.conn is None
        finally:
            with contextlib.suppress(Exception):
                o._release_maint_lock()


# ===================================================================================================== 12


def test_cell_12_with_the_setting_off_no_lane_is_opened(fx):
    with fx.owner() as o:
        tap = Tap(o)
        fx.call(SURFACE, json.dumps(light()))
        fx.call(PATTERN, pattern_payload(OQA))
        fx.call("engram_list", "{}")
        assert tap.served == []
        assert o._light.conn is None and o._heavy.conn is None


# ===================================================================================================== 13


def _break_knn_after_the_probe(env, monkeypatch) -> list:
    """The body's KNN statement raises; the probe (`k = 1`) passes. -> the Python cosine calls."""
    real = env.core.LentConnection.execute

    def execute(self, sql, *args):
        if "vec_nodes" in sql and "k = ?" in sql:
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, sql, *args)

    monkeypatch.setattr(env.core.LentConnection, "execute", execute)
    cosines = []
    real_cos = env.core._embedder.cosine_similarity
    monkeypatch.setattr(env.core._embedder, "cosine_similarity",
                        lambda a, b: cosines.append(1) or real_cos(a, b))
    return cosines


@pytest.mark.parametrize("payload,lane", [(light(), "light"), ({"query": QUERY_TEXT}, "heavy")],
                         ids=["light", "heavy"])
def test_cell_13_a_query_that_fails_in_the_call_gives_keywords_only_and_says_so(fx, monkeypatch, payload, lane):
    """Wrong build: only the early check."""
    with fx.owner() as o:
        cosines = _break_knn_after_the_probe(fx, monkeypatch)
        seen = spy_bodies(fx, o, monkeypatch)
        reply = body_of(surface(fx, o, payload, QUERY_TEXT))
    assert seen == [(SURFACE, lane)] and cosines == [], (seen, len(cosines))
    assert reply["match_count"] >= 1 and reply["search_methods"]["semantic_available"] is False, reply
    assert reply["vector_index"] == "unavailable", reply
    assert reply["semantic_search"] == fx.core.SEMANTIC_SEARCH_NO_INDEX_NOTE, reply
    assert "missing" not in reply["semantic_search"], reply


def test_cell_13_a_pattern_whose_query_fails_is_refused_by_name(fx, monkeypatch):
    with fx.owner() as o:
        texts = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())["texts"]
        cosines = _break_knn_after_the_probe(fx, monkeypatch)
        reply = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors(*texts))
    assert refused(reply, "vector_index_unavailable") and cosines == [], (reply, len(cosines))
    assert "disk I/O" not in json.dumps(reply), reply


def test_cell_13_a_swallowed_refusal_of_the_loop_still_refuses_the_pattern(fx, monkeypatch):
    """Never fewer results: a search site that swallowed the refusal does not turn it into an answer."""
    real = fx.core._semantic_search

    def swallowing(*args, **kwargs):
        with contextlib.suppress(fx.core.SemanticSearchNotRun):
            return real(*args, **kwargs)
        return []

    with fx.owner() as o:
        texts = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())["texts"]
        _break_knn_after_the_probe(fx, monkeypatch)
        monkeypatch.setattr(fx.core, "_semantic_search", swallowing)
        reply = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors(*texts))
    assert refused(reply, "vector_index_unavailable"), reply


def test_cell_13_outside_the_owner_the_loop_still_runs(fx, monkeypatch):
    cosines = []
    real_cos = fx.core._embedder.cosine_similarity
    monkeypatch.setattr(fx.core._embedder, "cosine_similarity",
                        lambda a, b: cosines.append(1) or real_cos(a, b))
    monkeypatch.setattr(fx.core, "_VEC_BACKEND_AVAILABLE", False)
    reply = json.loads(fx.call(SURFACE, json.dumps(light())))
    assert cosines and reply["search_methods"]["semantic_available"] is True, reply


# ===================================================================================================== 14


@pytest.mark.usefixtures("isolate_hook_loads")
@pytest.mark.parametrize("embedder", ["up", "down"])
def test_cell_14_recall_without_the_index_names_the_cause_up_to_the_hooks_output(
        own_env, monkeypatch, tmp_path, embedder):
    env = own_env()
    plant_missing_row(env, monkeypatch)
    env.set_flag(True)
    _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    if embedder == "down":
        def boom(text, model):
            raise RuntimeError("model broke")
        monkeypatch.setattr(env.core._embedder, "embed", boom)
    with env.owner() as o:
        seen = spy_bodies(env, o, monkeypatch)
        reply = json.loads(env.call(SURFACE, json.dumps(light())))
    assert seen == [(SURFACE, "light")], seen
    assert reply["match_count"] >= 1 and reply["vector_index"] == "unavailable", reply
    expected = env.core.SEMANTIC_SEARCH_NO_INDEX_NOTE if embedder == "up" else NOTE
    assert env.core.SEMANTIC_SEARCH_NO_INDEX_NOTE != NOTE
    assert reply["semantic_search"] == expected, reply
    assert HOOK_LINE in _hook_context(tmp_path, monkeypatch, reply).splitlines()


def test_cell_14_with_a_missing_row_a_call_over_its_limits_is_heavy_and_says_so(own_env, monkeypatch):
    """Amendment A2."""
    env = own_env()
    plant_missing_row(env, monkeypatch)
    _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    with env.owner() as o:
        seen = spy_bodies(env, o, monkeypatch)
        reply = body_of(surface(env, o, light(top_k=11), QUERY_TEXT))
    assert seen == [(SURFACE, "heavy")] and reply["vector_index"] == "unavailable", (seen, reply)
    assert reply["semantic_search"] == env.core.SEMANTIC_SEARCH_NO_INDEX_NOTE, reply


# ===================================================================================================== 15


def test_cell_15_a_reply_ready_after_the_deadline_is_unavailable_never_an_empty_answer(fx, monkeypatch):
    def late(*_args):
        time.sleep(1.0)
        return json.dumps({"match_count": 0})

    fx.set_flag(True)
    with fx.owner() as o:
        o.request_deadline = 0.6
        monkeypatch.setattr(sys.modules["engram_tool_reads"], "engram_surface", late)
        reply = json.loads(fx.call(SURFACE, json.dumps(light())))
    assert reply.get("status") == "unavailable" and "match_count" not in reply, reply


# ===================================================================================================== 16, 16b


@pytest.mark.parametrize("how", ["not_loaded", "no_table", "flag_off"])
@pytest.mark.parametrize("payload", [light(), light(top_k=11), {"query": QUERY_TEXT}, light(semantic=0)],
                         ids=["row", "over", "only_query", "semantic_zero"])
def test_cell_16_without_the_index_and_without_its_row_recall_is_refused(own_env, monkeypatch, how, payload):
    """Wrong build: the row for recall with the index is taken as good for both."""
    env = own_env()
    with env.owner() as o:
        _lose_index(env, o, monkeypatch, how)
        seen = spy_bodies(env, o, monkeypatch)
        cosines = []
        monkeypatch.setattr(env.core._embedder, "cosine_similarity", lambda a, b: cosines.append(1) or 0.0)
        reply = surface(env, o, payload, QUERY_TEXT)
    assert refused(reply, "vector_index_unavailable"), reply
    assert seen == [] and cosines == [], (seen, cosines)


def test_cell_16_with_the_row_the_keyword_reply_runs_on_the_light_lane(own_env, monkeypatch):
    env = own_env()
    plant_missing_row(env, monkeypatch)
    _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    with env.owner() as o:
        seen = spy_bodies(env, o, monkeypatch)
        reply = body_of(surface(env, o, light(), QUERY_TEXT))
    assert seen == [(SURFACE, "light")] and reply["vector_index"] == "unavailable", (seen, reply)
    assert reply["match_count"] >= 1, reply


@pytest.mark.parametrize("how", ["not_loaded", "no_table", "flag_off"])
@pytest.mark.parametrize("payload", [light(), light(top_k=11)], ids=["row", "over"])
def test_cell_16_recall_without_a_vector_is_not_refused_for_the_index(own_env, monkeypatch, how, payload):
    """With the embedder down (`available` false) the search never reaches the index, so it answers by keywords and
    still says the index is unavailable. Wrong build: never refuse (the cells above and below go red)."""
    env = own_env()
    with env.owner() as o:
        _lose_index(env, o, monkeypatch, how)
        seen = spy_bodies(env, o, monkeypatch)
        cosines = []
        monkeypatch.setattr(env.core._embedder, "cosine_similarity", lambda a, b: cosines.append(1) or 0.0)
        reply = body_of(env.ask(o, SURFACE, json.dumps(payload), env.vectors(available=False)))
    assert reply["vector_index"] == "unavailable" and reply["match_count"] >= 1, reply
    assert seen == [(SURFACE, "heavy")] and cosines == [], (seen, cosines)


@pytest.mark.parametrize("how", ["not_loaded", "no_table", "flag_off"])
def test_cell_16_empty_lists_from_an_embedder_that_is_up_are_still_refused(own_env, monkeypatch, how):
    """Empty lists with `available` true do not say the embedder is down. Wrong build: treat them as no vector."""
    env = own_env()
    with env.owner() as o:
        _lose_index(env, o, monkeypatch, how)
        seen = spy_bodies(env, o, monkeypatch)
        reply = env.ask(o, SURFACE, json.dumps(light()), env.vectors())
    assert refused(reply, "vector_index_unavailable") and seen == [], (seen, reply)


def test_cell_16_an_index_that_loads_on_light_only_still_refuses_on_heavy(own_env, monkeypatch):
    """A recall that must have the index is refused on the lane it would run on, not only by what `light` says.
    Wrong builds: check on `light` only; refuse on `heavy` whatever the embedder says."""
    env = own_env()
    with env.owner() as o:
        seen = spy_bodies(env, o, monkeypatch)
        assert body_of(surface(env, o, light(), QUERY_TEXT))["match_count"] >= 1  # opens `light` with the index
        _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))  # before `heavy` opens
        cosines = []
        monkeypatch.setattr(env.core._embedder, "cosine_similarity", lambda a, b: cosines.append(1) or 0.0)
        for payload in (light(top_k=11), {"query": QUERY_TEXT}):
            del seen[:]
            reply = surface(env, o, payload, QUERY_TEXT)
            assert refused(reply, "vector_index_unavailable"), (payload, reply)
            assert seen == [] and cosines == [], (payload, seen, cosines)
            assert not o._light.lock.locked() and not o._heavy.lock.locked()
        assert o._heavy.vec_failed and not o._light.vec_failed
        del seen[:]
        inside = body_of(surface(env, o, light(), QUERY_TEXT))
        assert seen == [(SURFACE, "light")] and "vector_index" not in inside, (seen, inside)
        del seen[:]
        down = body_of(env.ask(o, SURFACE, json.dumps(light(top_k=11)), env.vectors(available=False)))
        assert seen == [(SURFACE, "heavy")] and down["vector_index"] == "unavailable", (seen, down)
        assert down["match_count"] >= 1 and cosines == [], (down, cosines)


@pytest.mark.parametrize("how", ["not_loaded", "no_table", "flag_off"])
def test_cell_16b_recall_that_asks_for_no_semantic_search_answers_without_the_index(own_env, monkeypatch, how):
    """Amendment A1. Wrong build: refuse every recall when the index is missing."""
    env = own_env()
    payload = json.dumps({"query": QUERY_TEXT, "semantic": False})
    with env.owner() as o:
        _lose_index(env, o, monkeypatch, how)
        direct = env.tool_reads().engram_surface(payload)
        seen = spy_bodies(env, o, monkeypatch)
        reply = surface(env, o, payload)
    assert seen == [(SURFACE, "heavy")], (seen, reply)
    answer = body_of(reply)
    assert answer["match_count"] >= 1 and "vector_index" not in answer and "semantic_search" not in answer, answer
    assert normalise(reply["result"]) == normalise(direct)


# ===================================================================================================== A4, A6


def test_a4_query_is_not_refused_without_the_index(own_env, monkeypatch):
    env = own_env()
    _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    with env.owner() as o:
        reply = body_of(env.ask(o, QUERY, PAYLOADS[QUERY], env.vectors(QUERY_TEXT)))
    assert reply["results"] and reply["vector_index"] == "unavailable", reply
    assert reply["semantic_search"] == env.core.SEMANTIC_SEARCH_NO_INDEX_NOTE, reply


def test_a6_the_failed_load_is_logged_once_for_each_lane_and_names_it(own_env, monkeypatch, caplog):
    env = own_env()
    _break_vector_extension(monkeypatch, env, pytest.importorskip("sqlite_vec"))
    with caplog.at_level("WARNING", logger="engramd_owner"), env.owner() as o:
        for _ in range(2):
            surface(env, o, light())
            direct_list(env, o)
    lines = [r.getMessage() for r in caplog.records if "sqlite-vec" in r.getMessage()]
    assert len(lines) == 2 and "light" in lines[0] and "heavy" in lines[1], lines


# ===================================================================================================== C10


def _ping(env, owner) -> dict:
    return owner._handle_ping({}, time.monotonic() + 5)["result"]


def test_c10_a_slow_light_body_is_warned_once_an_hour_and_counted_in_the_ping(fx, monkeypatch, caplog):
    clock = [1000.0]
    takes = [0.0]

    def body(*_args):
        clock[0] += takes[0]
        return json.dumps({"match_count": 0})

    def lines():
        return [r.getMessage() for r in caplog.records if "light lane" in r.getMessage()]

    with caplog.at_level("WARNING", logger="engramd_owner"), fx.owner() as o:
        o._hold_clock = lambda: clock[0]
        spy_bodies(fx, o, monkeypatch, stub=body)
        ask = lambda **change: surface(fx, o, light(query=MARK, **change))  # noqa: E731
        takes[0] = 0.5
        ask()
        assert lines() == [] and "slow_light_holds" not in _ping(fx, o)
        takes[0] = 0.75
        ask(top_k=11)  # heavy: not a light body
        assert lines() == [] and "slow_light_holds" not in _ping(fx, o)
        ask()
        ask()
        assert len(lines()) == 1 and SURFACE in lines()[0] and "0.75" in lines()[0], lines()
        assert MARK not in caplog.text
        assert _ping(fx, o)["slow_light_holds"] == {SURFACE: 2}
        clock[0] += 3600
        ask()
        assert len(lines()) == 2 and _ping(fx, o)["slow_light_holds"] == {SURFACE: 3}


def test_c10_a_call_that_only_looked_at_the_index_on_light_is_not_a_slow_light_body(fx, monkeypatch, caplog):
    """The count and the warning say that a measured row no longer holds, so a long hold in which no body ran on
    light adds nothing. The same hold around a body on light is counted. Wrong build: count every light hold."""
    clock = [1000.0]

    def lines():
        return [r.getMessage() for r in caplog.records if "light lane" in r.getMessage()]

    with caplog.at_level("WARNING", logger="engramd_owner"), fx.owner() as o:
        o._hold_clock = lambda: clock[0]
        seen = spy_bodies(fx, o, monkeypatch, stub=_no_match)
        real = o._index_usable

        def slow_look(core, lane):
            if lane is o._light:
                clock[0] += 0.75  # the time passes on light, before it is known where the body runs
            return real(core, lane)

        monkeypatch.setattr(o, "_index_usable", slow_look)
        body_of(surface(fx, o, light(top_k=11)))  # no row covers it: light looks at the index, heavy runs the body
        assert seen == [(SURFACE, "heavy")] and clock[0] == 1000.75, (seen, clock)
        assert lines() == [] and "slow_light_holds" not in _ping(fx, o)
        body_of(surface(fx, o, light()))
        assert seen[1:] == [(SURFACE, "light")] and clock[0] == 1001.5, (seen, clock)
        assert len(lines()) == 1 and "0.75" in lines()[0], lines()
        assert _ping(fx, o)["slow_light_holds"] == {SURFACE: 1}


# ===================================================================================================== X1, X2


@pytest.mark.parametrize("ending,reason", [("exception", "tool_read_body_failed"), ("deadline", "deadline_exceeded")])
def test_x1_the_light_lock_is_free_after_a_light_call_that_failed(fx, monkeypatch, ending, reason):
    """Cell 07 is for the heavy lock. Wrong builds: the light lock released only after a call that answered; not
    released when the deadline's interrupt leaves the body."""
    ran = []

    with fx.owner() as o:
        body_of(surface(fx, o, light(), QUERY_TEXT))  # `light` is open before the call that fails

        def failing(*_args):
            ran.append(lane_of(fx, o))
            if ending == "exception":
                raise ValueError("body")
            time.sleep(1.2)
            fx.core._get_db().execute(_SLOW_SQL).fetchall()  # the interrupt leaves the body
            return "{}"

        with monkeypatch.context() as broken:
            broken.setattr(sys.modules["engram_tool_reads"], SURFACE, failing)
            params = {"payload_json": json.dumps(light()), "vectors": fx.vectors(QUERY_TEXT)}
            reply = _ask_with_deadline(fx, o, SURFACE, params, 1.0 if ending == "deadline" else 20.0)
        assert refused(reply, reason) and ran == ["light"], (reply, ran)
        seen = spy_bodies(fx, o, monkeypatch)
        after = surface(fx, o, light(), QUERY_TEXT)
        assert body_of(after)["match_count"] >= 1 and seen == [(SURFACE, "light")], (after, seen)
        assert not o._light.lock.locked()


def test_x2_an_owner_holding_both_lanes_does_not_delay_the_owner_of_another_store(own_env, monkeypatch):
    """Store B is a copy of store A with one claim of its own, so a reply shows whose store was read. A's lanes are
    held by running bodies, so a lock taken around the body counts too, not only `lane.lock`. Wrong builds: a lane
    lock made once for the module; a lock file shared by the host."""
    env = own_env()
    home_b = env.base / "b"
    shutil.copytree(env.home, home_b)
    conn = sqlite3.connect(str(home_b / "knowledge.db"))
    try:
        conn.execute("UPDATE nodes SET claim = ?, recall_summary = NULL WHERE id = ?", (MARK, env.ids[-1]))
        conn.commit()
    finally:
        conn.close()
    tool_reads = sys.modules["engram_tool_reads"]
    entered, release = threading.Semaphore(0), threading.Event()

    with env.owner() as a:
        b = env.eo.EngramdOwner(home_b)
        b.start(install_signal_handlers=False)
        try:
            def held_on_a(real):
                def body(*args):
                    if lane_of(env, a) == "none":  # not A's connection: B's call runs as usual
                        return real(*args)
                    entered.release()
                    assert release.wait(30)
                    return "{}"
                return body

            for name in (SURFACE, "engram_list"):
                monkeypatch.setattr(tool_reads, name, held_on_a(getattr(tool_reads, name)))
            with running(lambda: surface(env, a, light(), QUERY_TEXT)) as on_light, \
                    running(lambda: direct_list(env, a)) as on_heavy:
                try:
                    assert entered.acquire(timeout=30) and entered.acquire(timeout=30)
                    recall = surface(env, b, light(), QUERY_TEXT)
                    listed = direct_list(env, b, 5.0)
                    assert body_of(recall)["match_count"] >= 1, recall
                    assert listed.get("status") == "ok" and MARK in listed["result"], listed
                    assert on_light == [] and on_heavy == [], "A's lanes were not held while B was asked"
                finally:
                    release.set()
            assert on_light[0]["status"] == "ok" and on_heavy[0]["status"] == "ok", (on_light, on_heavy)
        finally:
            b.stop()
