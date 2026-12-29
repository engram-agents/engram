"""Cells for the cut of very long recall text (part of #5297).

The surface daemon and the hook's keyword fallback cut the `engram_surface` arguments to the limits of the one
measured row of `engramd_owner.MEASURED_LIGHT`, through `engramd_client.cut_surface_args`. With
`engramd.embedding_reads_via_owner` on, the daemon's call then fits the owner's `light` row; the fallback's call never
does, and there the cut keeps the owner request under `MAX_REQUEST_BYTES`. With the setting off neither applies.
The numbered cells are those of the spec, with their numbers in the test names.

The limits are written here as literals: a cell that read them from the code would follow a wrong number.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import importlib.util
import io
import json
import socket
import sys
import threading
import types
from pathlib import Path
from unittest.mock import patch

import pytest

import engramd_client as ec

from _owner_platform import requires_linux_owner
from _short_socket import short_socket_path
from test_s3b_embedding_reads_5438 import SRC, SURFACE, Tap
from test_u4_read_lanes_5297 import fx, spy_bodies  # noqa: F401 -- `fx` is a fixture

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

HOOKS = SRC / "hooks" / "claude"
MAX_CHARS = 64_000
MAX_BYTES = 130_362
LONG = 400_000
MARK = "zebra5297secret"
TAIL = "tail of the last answer"

CHARS = {"ascii": "a", "chinese": "\u4e2d", "beyond_bmp": "\U0001F600"}


# ---------------------------------------------------------------- helpers ---

def _bytes(args: dict) -> int:
    return len(json.dumps(args).encode())


def _args(query, embed=..., **extra) -> dict:
    """Arguments as the daemon builds them; `embed` is the value of `embed_query`."""
    args = {"query": query, "top_k": 10, "semantic": True}
    if embed is not ...:
        args["embed_query"] = embed
    args["include_query_embedding"] = True
    args.update(extra)
    return args


def _cut(args: dict) -> dict:
    """The function, and the promise that the caller's dict is not changed."""
    before = copy.deepcopy(args)
    out = ec.cut_surface_args(args)
    assert args == before, "the caller's dict was changed"
    return out


def _at(args: dict, n: int) -> dict:
    """The contract's arguments for a query of `n` characters."""
    q, e = args["query"], args.get("embed_query")
    out = dict(args)
    out["query"] = q[:n]
    if isinstance(e, str):
        out["embed_query"] = e[:n + max(0, len(e) - len(q))]
    return out


def _assert_maximal(args: dict, out: dict) -> None:
    n = len(out["query"])
    assert 1 <= n < len(args["query"]), n
    assert out == _at(args, n)
    assert n <= MAX_CHARS and _bytes(out) <= MAX_BYTES, (n, _bytes(out))
    assert n + 1 > MAX_CHARS or _bytes(_at(args, n + 1)) > MAX_BYTES, "one more character would fit"


def _at_byte_limit(ch: str, embed: bool, over: int) -> dict:
    """Arguments of exactly MAX_BYTES + `over` bytes, mostly `ch`."""
    empty = _args("", TAIL + "\n\n" if embed else ...)
    width = (len(json.dumps(ch)) - 2) * (2 if embed else 1)
    room = MAX_BYTES + over - _bytes(empty)
    count, rest = divmod(room, width)
    if embed:  # the rest goes into the tail, one byte each, so the query stays one kind of character
        query = ch * count
        args = _args(query, TAIL + "t" * rest + "\n\n" + query)
    else:
        args = _args(ch * count + "a" * rest)
    assert _bytes(args) == MAX_BYTES + over
    return args


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "engram"
    h.mkdir()
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")  # the fallback sets it; put back after the cell
    monkeypatch.setattr(sys, "path", list(sys.path))
    if str(HOOKS) not in sys.path:
        sys.path.insert(0, str(HOOKS))
    return h


class _Client:
    def __init__(self, reply=None):
        self.reply, self.calls = {"match_count": 0, "matched_ids": []} if reply is None else reply, []

    def call(self, tool, args):
        self.calls.append((tool, args))
        return self.reply


def _daemon(client=None):
    mod = _load(HOOKS / "engram-surface-daemon.py", "daemon_cut_5297")
    mod._client = client or _Client()
    return mod


def _exchange(daemon, request: dict) -> bytes:
    """One request through the real `handle_client`. The daemon reads on a thread: a long request does not fit the
    socket buffer."""
    ours, theirs = socket.socketpair()
    thread = threading.Thread(target=daemon.handle_client, args=(theirs, None), daemon=True)
    thread.start()
    with ours:
        ours.settimeout(20)
        ours.sendall((json.dumps(request) + "\n").encode("utf-8"))
        data = b""
        while True:
            chunk = ours.recv(8192)
            if not chunk:
                break
            data += chunk
    thread.join(timeout=20)
    assert not thread.is_alive()
    return data


def _fallback(monkeypatch, query) -> list:
    """The real `query_fts_fallback` with a stand-in `engram_client`; -> the calls it made."""
    client = _Client()
    fake = types.ModuleType("engram_client")
    fake.EngramClient = lambda **kw: client
    hook = _load(HOOKS / "engram-surface-hook.py", "surface_cut_5297")
    monkeypatch.setitem(sys.modules, "engram_client", fake)
    result = hook.query_fts_fallback(query)
    assert result == client.reply, result
    return client.calls


# ===================================================================================================== 1


def test_cell_01_the_constants_are_the_measured_values():
    assert (ec.SURFACE_QUERY_MAX_CHARS, ec.SURFACE_PAYLOAD_MAX_BYTES) == (MAX_CHARS, MAX_BYTES)


@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
def test_cell_01_the_character_limit(embed):
    """Only ASCII can reach the character limit inside the byte limit (any other character is 6 bytes or more)."""
    def make(n):
        query = "a" * n
        return _args(query, "t\n\n" + query if embed else ...)

    at, over = make(MAX_CHARS), make(MAX_CHARS + 1)
    assert _bytes(over) <= MAX_BYTES, "the cell must test the character limit alone"
    assert _cut(at) == at and json.dumps(_cut(at)) == json.dumps(at)
    out = _cut(over)
    assert len(out["query"]) == MAX_CHARS
    _assert_maximal(over, out)
    if embed:
        assert out["embed_query"] == "t\n\n" + out["query"]


@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
@pytest.mark.parametrize("kind", sorted(CHARS))
def test_cell_01_the_byte_limit(kind, embed):
    """Printable ASCII cannot reach the byte limit inside the character limit, so the ASCII case is an ASCII
    control character (six bytes in JSON)."""
    ch = "\x01" if kind == "ascii" else CHARS[kind]
    at, over = _at_byte_limit(ch, embed, 0), _at_byte_limit(ch, embed, 1)
    assert len(over["query"]) <= MAX_CHARS, "the cell must test the byte limit alone"
    assert json.dumps(_cut(at)) == json.dumps(at)
    out = _cut(over)
    _assert_maximal(over, out)
    if embed:
        assert out["embed_query"].startswith(TAIL) and out["embed_query"].endswith("\n\n" + out["query"])
        assert out["embed_query"] == over["embed_query"][:-(len(over["query"]) - len(out["query"]))]


@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
@pytest.mark.parametrize("ch", ["a", "\u4e2d", "\U0001F600", "\ud800"],
                         ids=["ascii", "chinese", "beyond_bmp", "lone_surrogate"])
def test_cell_01_a_long_prompt_is_cut_to_the_longest_that_fits_and_keeps_its_start(ch, embed):
    query = MARK + " " + ch * LONG
    args = _args(query, TAIL + "\n\n" + query if embed else ...)
    out = _cut(args)
    _assert_maximal(args, out)
    assert out["query"].startswith(MARK)
    assert list(out) == list(args), "the key order is part of the payload"
    if embed:
        assert out["embed_query"] == TAIL + "\n\n" + out["query"]


# ===================================================================================================== 2


@requires_linux_owner
@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
@pytest.mark.parametrize("filler", [".", "\u3002"], ids=["ascii", "chinese"])
def test_cell_02_a_very_long_prompt_runs_on_the_light_lane(fx, monkeypatch, tmp_path, filler, embed):
    """The real `query_daemon`, the real daemon `handle_client`, the real client's `call` and the real owner."""
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "path", list(sys.path))
    hook = _load(HOOKS / "engram-surface-hook.py", "surface_cut_owner_5297")
    import engram_client
    client = engram_client.EngramClient.__new__(engram_client.EngramClient)
    client._tools = {SURFACE: fx.srv.engram_surface}
    daemon = _daemon(client)
    head = "amber basalt "
    prompt = head + filler * (LONG - len(head))
    fx.set_flag(True)
    with fx.owner() as o, short_socket_path() as sock:
        seen = spy_bodies(fx, o, monkeypatch)
        tap = Tap(o)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(sock))
            server.listen(1)
            monkeypatch.setattr(hook, "SOCKET_PATH", str(sock))
            thread = threading.Thread(target=lambda: daemon.handle_client(server.accept()[0], None), daemon=True)
            thread.start()
            result = hook.query_daemon(prompt, embed_query=TAIL + "\n\n" + prompt if embed else None)
            thread.join(timeout=30)
            assert not thread.is_alive()
        sent = [r["params"]["payload_json"] for m, r, _ in tap.calls if m == SURFACE]
        assert len(sent) == 1, tap.served
        covered = fx.eo._covered_states(fx.tool_reads(), SURFACE, sent[0])
    assert covered == {"usable"}, (len(sent[0].encode()), covered)
    assert seen == [(SURFACE, "light")], seen
    payload = json.loads(sent[0])
    assert prompt.startswith(payload["query"]) and payload["query"].startswith(head)
    assert ("embed_query" in payload) is embed
    assert isinstance(result, dict) and result.get("match_count", 0) >= 1, result


# ===================================================================================================== 3


def test_cell_03_the_row_reads_the_constants():
    """A source check: the row's two limits are the names of `engramd_client`, not numbers of their own. (A
    monkeypatch plus a reload of the owner module would leave a second copy of it in the test process.)"""
    tree = ast.parse((SRC / "engramd_owner.py").read_text(encoding="utf-8"))
    (rows,) = [n.value for n in tree.body if isinstance(n, ast.Assign)
               and any(getattr(t, "id", "") == "MEASURED_LIGHT" for t in n.targets)]
    (row,) = rows.elts
    keywords = {k.arg: k.value for k in row.keywords}
    assert ast.unparse(keywords["max_payload_bytes"]) == "ec.SURFACE_PAYLOAD_MAX_BYTES"
    fields = {k.value: v for k, v in zip(keywords["fields"].keys, keywords["fields"].values)}
    assert ast.unparse(fields["query"]) == "_Text(max_chars=ec.SURFACE_QUERY_MAX_CHARS)"


# ===================================================================================================== 4


@pytest.mark.parametrize("ch", ["a", "\u4e2d"], ids=["ascii", "chinese"])
def test_cell_04_the_fallback_cuts_and_stays_keyword_only(home, monkeypatch, ch):
    prompt = MARK + " " + ch * LONG
    ((tool, args),) = _fallback(monkeypatch, prompt)
    assert tool == SURFACE and set(args) == {"query", "top_k", "semantic"}
    assert args["semantic"] is False
    assert args["query"].startswith(MARK)
    _assert_maximal({"query": prompt, "top_k": 10, "semantic": False}, args)


@requires_linux_owner
def test_cell_04_a_very_long_chinese_fallback_stays_a_request_the_owner_takes(home, monkeypatch):
    """With the owner reading: uncut, the request line is over the client's cap; cut, it is under it, and it is still
    not a `light` call."""
    import engram_tool_reads
    import engramd_owner

    def request_line(args: dict) -> bytes:
        """The line as `engramd_client._call_mapped` writes it, with the vectors block of a keyword search."""
        params = {"payload_json": json.dumps(args),
                  "vectors": {"model": "m", "available": False, "texts": [], "data": []}}
        request = {"contract_version": ec.CONTRACT_VERSION, "method": SURFACE, "params": params, "request_id": None}
        return (json.dumps(request, allow_nan=False) + "\n").encode("utf-8")

    prompt = "\u4e2d" * 150_000
    ((_, args),) = _fallback(monkeypatch, prompt)
    assert len(request_line({"query": prompt, "top_k": 10, "semantic": False})) > ec.MAX_REQUEST_BYTES
    assert len(request_line(args)) <= ec.MAX_REQUEST_BYTES
    assert engramd_owner._covered_states(engram_tool_reads, SURFACE, json.dumps(args)) == frozenset()


# ===================================================================================================== 5


ORDINARY = {
    "short": "how do we rank recall?",
    "multi_line": "first line\n\n  second line\twith a tab\n```\ncode \"quoted\" \\ here\n```\n",
    "chinese": "\u6211\u4eec\u5982\u4f55\u6392\u5e8f\u53ec\u56de\u7ed3\u679c\uff1f",
    "emoji": "ship it \U0001F680\U0001F389 now",
    "a_long_paste": "traceback line\n" * 1_000,
}


@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
@pytest.mark.parametrize("case", sorted(ORDINARY))
def test_cell_05_an_ordinary_prompt_is_untouched(home, case, embed):
    query = ORDINARY[case]
    args = _args(query, TAIL + "\n\n" + query if embed else ...)
    assert json.dumps(_cut(args)).encode() == json.dumps(args).encode()
    daemon = _daemon()
    request = {"query": query, "top_k": 10}
    if embed:
        request["embed_query"] = args["embed_query"]
    _exchange(daemon, request)
    ((_, got),) = daemon._client.calls
    assert json.dumps(got).encode() == json.dumps(args).encode()


@pytest.mark.parametrize("case", sorted(ORDINARY))
def test_cell_05_an_ordinary_prompt_through_the_fallback(home, monkeypatch, case):
    ((_, args),) = _fallback(monkeypatch, ORDINARY[case])
    assert json.dumps(args) == json.dumps({"query": ORDINARY[case], "top_k": 10, "semantic": False})


# ===================================================================================================== 6


def test_cell_06_the_route_ledger_records_the_full_prompt(home, monkeypatch, tmp_path):
    """One real `main()` against the real daemon handler: the daemon is sent the full prompt, the search gets the
    cut one, and the route ledger's line records the full one."""
    session = "sess-cut-5297"
    live = home / "probe" / "mods-recall" / session
    live.mkdir(parents=True)
    head = "amber basalt "
    prompt = head + "." * (LONG - len(head) - 4) + " end"
    client = _Client()
    daemon = _daemon(client)
    received = []
    real_loads = json.loads

    def loads(text, *a, **kw):
        value = real_loads(text, *a, **kw)
        received.append(value)
        return value

    daemon.json = types.SimpleNamespace(loads=loads, dumps=json.dumps)
    hook = _load(HOOKS / "engram-surface-hook.py", "surface_cut_ledger_5297")
    for name, value in {
        "_get_auto_surface_config": lambda: {
            "idf_gate_enabled": False, "short_prompt_threshold_chars": 0, "prev_response_tail_chars": 0},
        "detect_harness": lambda: "claude-code",
        "_spawn_daemon_relaunch": lambda script: None,
        "_query_attached_packs": lambda *a, **kw: [],
    }.items():
        monkeypatch.setattr(hook, name, value)
    emitter = types.ModuleType("engram_log_emitter")
    emitter.Emitter = type("Emitter", (), {
        "init": classmethod(lambda cls, **kw: cls()), "emit": lambda self, **kw: "id"})
    monkeypatch.setitem(sys.modules, "engram_log_emitter", emitter)
    stdin = json.dumps({"prompt": prompt, "session_id": session, "transcript_path": ""})
    with short_socket_path() as sock, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(sock))
        server.listen(1)
        monkeypatch.setattr(hook, "SOCKET_PATH", str(sock))
        thread = threading.Thread(target=lambda: daemon.handle_client(server.accept()[0], None), daemon=True)
        thread.start()
        with patch.object(sys, "stdin", io.StringIO(stdin)), patch("sys.stdout", io.StringIO()):
            with contextlib.suppress(SystemExit):
                hook.main()
        thread.join(timeout=20)
        assert not thread.is_alive()
    (line,) = (live / "routes" / "prompt_surface.jsonl").read_text().splitlines()
    row = json.loads(line)
    assert row["source"] == "daemon" and row["query"] == prompt
    assert [r["query"] for r in received if "query" in r] == [prompt], "the hook's own message is not cut"
    ((_, args),) = client.calls
    assert args["query"] == prompt[:MAX_CHARS]


# ===================================================================================================== 7


def test_cell_07_blanks_then_text(home):
    """The text after the blanks is lost for the search. Accepted."""
    query = " " * MAX_CHARS + MARK
    out = _cut(_args(query))
    assert out["query"] == " " * MAX_CHARS
    daemon = _daemon()
    reply = json.loads(_exchange(daemon, {"query": query}))
    assert reply["status"] == "ok", reply
    ((_, got),) = daemon._client.calls
    assert got["query"] == " " * MAX_CHARS


@requires_linux_owner
def test_cell_07_the_server_answers_a_query_of_blanks(fx):
    fx.set_flag(False)  # the fixture graph is module-wide and cell 2 leaves the owner flag on
    reply = json.loads(fx.srv.engram_surface(payload_json=json.dumps(_args(" " * MAX_CHARS))))
    assert "error" not in reply and reply.get("status") not in ("rejected", "unavailable"), reply


# ===================================================================================================== 8


def _lines(text: str) -> list:
    return [ln for ln in text.splitlines() if "[engram-daemon]" in ln]


@pytest.mark.parametrize("embed", [False, True], ids=["query_only", "embed_query"])
def test_cell_08_one_line_with_lengths_and_no_text(home, capsys, embed):
    query = MARK + " " + "a" * LONG
    request = {"query": query, "top_k": 10}
    if embed:
        request["embed_query"] = TAIL + "\n\n" + query
    daemon = _daemon()
    _exchange(daemon, request)
    err = capsys.readouterr().err
    (line,) = _lines(err)
    ((_, got),) = daemon._client.calls
    assert str(len(query)) in line and str(len(got["query"])) in line, line
    if embed:
        assert str(len(request["embed_query"])) in line and str(len(got["embed_query"])) in line, line
    assert MARK not in err and "aaaa" not in err and TAIL not in err


def test_cell_08_no_line_when_nothing_is_cut(home, capsys):
    _exchange(_daemon(), {"query": "a" * 1_000, "embed_query": "tail\n\n" + "a" * 1_000})
    assert _lines(capsys.readouterr().err) == []


def test_cell_08_a_stderr_that_raises_changes_nothing_in_the_reply(home, monkeypatch, capsys):
    request = {"query": "a" * LONG, "top_k": 10}
    expected = _exchange(_daemon(), request)
    written = []

    class Broken:
        def write(self, text):
            written.append(text)
            raise OSError("stderr is gone")

        def flush(self):
            raise OSError("stderr is gone")

    daemon = _daemon()
    with monkeypatch.context() as broken:
        broken.setattr(sys, "stderr", Broken())
        got = _exchange(daemon, request)
    assert written, "no line was tried"
    assert got == expected and json.loads(got)["status"] == "ok"
    ((_, args),) = daemon._client.calls
    assert len(args["query"]) == MAX_CHARS


# ===================================================================================================== 9


@pytest.mark.parametrize("args", [
    {"query": 5, "embed_query": "e" * LONG},
    {"query": None},
    {"query": ["a" * 10] * 20_000},
    {"top_k": 10},
    {"query": ""},
    {"query": "", "embed_query": "e" * LONG},
    {"query": "q" * 10, "embed_query": "e" * LONG},  # no n >= 1 fits beside this tail
    {"query": "q" * LONG, "embed_query": "e" * LONG + "q" * LONG},
    {"query": "short", "embed_query": "s"},
], ids=["number", "null", "list", "absent", "empty", "empty_huge_embed", "huge_tail_short_query",
        "huge_tail_long_query", "short_embed_short_query"])
def test_cell_09_returned_unchanged(args):
    assert _cut(args) == args


@pytest.mark.parametrize("embed", [..., None, 3, "short", ""], ids=["absent", "null", "number", "short", "empty"])
def test_cell_09_a_long_query_beside_an_odd_embed_query(embed):
    """`embed_query` absent, not a string, or shorter than `query`: the query is cut, the other stays."""
    args = _args("a" * LONG, embed)
    out = _cut(args)
    assert out["query"] == "a" * MAX_CHARS
    assert out == _args("a" * MAX_CHARS, embed)


def test_cell_09_an_embed_query_shorter_than_the_query_but_longer_than_the_cut():
    args = _args("\u4e2d" * 50_000, "\u6587" * 40_000)
    out = _cut(args)
    _assert_maximal(args, out)
    assert out["embed_query"] == "\u6587" * len(out["query"])
