"""An in-process FAKE engramd owner for tests that must run on every host (U6a, #3664).

The real owner refuses to start off Linux (Darwin arm is #3666), so a differential
harness written only against it cannot be shown to FAIL on a Mac. This stub speaks the
client's wire (`{"contract_version","method","params","request_id"}` newline-framed JSON
over an AF_UNIX stream socket) for exactly four methods:

  * `ping`  -> ok
  * `chain` -> the typed generalization-chain op (#3740): `{"node_id", "max_depth"}`, a faithful
               stand-in of the real owner's (same validation order and reason strings, the
               clamp, the serialised-reply bound, and the walk RUN BY CALLING
               engram_core.generalization_chain on a read-only connection -- not a copy of it).
               tests/test_engramd_client_chain_3740.py compares it to a REAL owner.
  * `df`    -> the IDF batch statement over `{"terms": [...]}`: a faithful stand-in of the
               real owner's typed `df` op (same validation order, same reason strings, the
               byte-exact statement on a read-only connection; a store without the vocab
               table -> `vocab_table_absent`). tests/test_engramd_client_df_shim_3665.py
               compares it to a REAL owner reason-by-reason, so it cannot drift silently.
  * `read`  -> the statement must equal, byte for byte, an entry of the committed
               `src/engram/engramd_read_templates.json` (else `unregistered_template`,
               the real owner's reason), and is executed against a read-only connection
               to `<home>/knowledge.db`; rows go back as JSON lists in SQLite order. The IDF
               batch statement is refused here with `refused_at_load` / detail
               `virtual_table_template` (the real owner's answer since #3753: the committed
               registry still lists it, the owner drops it at load, and says so rather than
               calling it unregistered); it travels only as `df`.

It is a stand-in for the transport and the registry gate, NOT a re-implementation of the
owner (no authorizer, no deadline, no size cap). Live-owner cells stay the Linux seat's.

`SnapshotOwner` (at the bottom) adds a `snapshot` op with per-test behaviours; it was lifted here from
test_backup_owner_snapshot_3872.py and test_fix_git_backup_owner_snapshot_2652.py (engram-alpha#5063, B-2)
so the checkpoint cells share ONE definition. `Spy` and `live_connects` were lifted with it.
"""
from __future__ import annotations

import builtins
import json
import os
import re
import socket
import sqlite3
import stat
import tempfile
import threading
from pathlib import Path

# Literal copies on purpose (the fake is an independent stand-in; the pin cells in
# test_engramd_client_df_shim_3665.py assert each equals the production constant).
IDF_BATCH_SQL = "SELECT term, doc FROM nodes_fts_vocab WHERE term IN (SELECT value FROM json_each(?))"
DF_TERMS_MAX = 1000
DF_TERM_MAX_BYTES = 256
_DF_VOCAB_DDL_SQL = "SELECT sql FROM sqlite_master WHERE name = 'nodes_fts_vocab'"
_DF_VOCAB_VARIANT_RE = re.compile(
    r"""USING\s+fts5vocab\s*\(\s*(?:"[^"]*"|'[^']*'|\[[^\]]*\]|`[^`]*`|[\w$]+)\s*,\s*["'\[`]?\s*(\w+)\s*["'\]`]?\s*\)""",
    re.IGNORECASE,
)
_DF_SQL_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)|--[^\n]*", re.DOTALL)

# #3740: the typed `chain` op. Literal copies too (pinned in tests/test_engramd_client_chain_3740.py).
CHAIN_OP = "chain"
CHAIN_NODE_ID_MAX_BYTES = 256
CHAIN_MAX_DEPTH_CAP = 4
CHAIN_RESULT_MAX_BYTES = 8 * 1024 * 1024

# #3833: the real owner's failure answers. Literal copies too (engramd_owner._read_failed and the
# dispatch catch-all; pinned in tests/test_fake_owner_sqlite_failure_3833.py).
READ_FAILED_REMEDY = (
    "the statement was admitted but could not complete (an over-limit value, a locked or "
    "damaged store); see the owner log"
)
INTERNAL_ERROR_REMEDY = "owner bug (an unexpected exception inside the owner, not an outage): see the owner log"

_TEMPLATES = Path(__file__).resolve().parent.parent / "src" / "engram" / "engramd_read_templates.json"


def registered_sql() -> set:
    return {t["sql"] for t in json.loads(_TEMPLATES.read_text())["templates"]}


def statement_of(method, params):
    """The (sql, args) a request stands for: `df` is the IDF batch statement bound to the
    JSON-encoded term list; `read` is its own sql/args; `chain` (#3740) is NOT a SQL statement
    (the owner runs engram_core's walk), so it is recorded at METHOD level as
    ("chain", [node_id, max_depth]); anything else is (None, None)."""
    params = params or {}
    if method == "df":
        return IDF_BATCH_SQL, [json.dumps(params.get("terms"))]
    if method == "read":
        return params.get("sql"), params.get("args")
    if method == "chain":
        return CHAIN_OP, [params.get("node_id"), params.get("max_depth")]
    return None, None


def _rej(reason, detail, remedy="n/a"):
    return {"status": "rejected", "reason": reason, "detail": detail, "remedy": remedy}


def _read_failed(exc):
    """The real owner's `read_failed` rejection for a sqlite3.Error while serving a read."""
    return _rej("read_failed", f"{type(exc).__name__}: {exc}"[:200], READ_FAILED_REMEDY)


def _internal_error(exc):
    """The real owner's `internal_error` rejection for an unexpected exception in a handler."""
    return _rej("internal_error", f"{type(exc).__name__}: {exc}"[:200], INTERNAL_ERROR_REMEDY)


def df_refusal(params):
    """None when valid, else the rejection -- the real owner's order: shape, list, empty,
    too many, then per element in index order not-str, empty, too long (UTF-8 bytes)."""
    if not isinstance(params, dict) or set(params) != {"terms"}:
        return _rej("df_params_shape", "df params must be a dict with exactly the key 'terms'")
    terms = params["terms"]
    if not isinstance(terms, list):
        return _rej("df_terms_not_list", "'terms' must be a list")
    if not terms:
        return _rej("df_terms_empty", "'terms' is an empty list")
    if len(terms) > DF_TERMS_MAX:
        return _rej("df_terms_too_many", f"'terms' has {len(terms)} entries")
    for i, term in enumerate(terms):
        if not isinstance(term, str):
            return _rej("df_term_not_str", f"terms[{i}] is not a string")
        if term == "":
            return _rej("df_term_empty", f"terms[{i}] is the empty string")
        if len(term.encode("utf-8", "surrogatepass")) > DF_TERM_MAX_BYTES:
            return _rej("df_term_too_long", f"terms[{i}] exceeds {DF_TERM_MAX_BYTES} UTF-8 bytes")
    return None


def chain_refusal(params):
    """None when valid, else the rejection -- the real owner's order: shape, node_id type,
    empty, too long (UTF-8 bytes, surrogatepass), not encodable, max_depth type (bool is not
    an int), max_depth negative. A max_depth above the cap is clamped by the caller."""
    if not isinstance(params, dict) or set(params) != {"node_id", "max_depth"}:
        return _rej("chain_params_shape", "chain params must be a dict with exactly 'node_id' and 'max_depth'")
    node_id, max_depth = params["node_id"], params["max_depth"]
    if not isinstance(node_id, str):
        return _rej("chain_node_id_not_str", "'node_id' must be a string")
    if node_id == "":
        return _rej("chain_node_id_empty", "'node_id' is the empty string")
    if len(node_id.encode("utf-8", "surrogatepass")) > CHAIN_NODE_ID_MAX_BYTES:
        return _rej("chain_node_id_too_long", f"'node_id' exceeds {CHAIN_NODE_ID_MAX_BYTES} UTF-8 bytes")
    try:
        node_id.encode("utf-8")
    except UnicodeEncodeError:
        return _rej("chain_node_id_not_utf8", "'node_id' contains a lone surrogate")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int):
        return _rej("chain_max_depth_not_int", "'max_depth' must be an integer")
    if max_depth < 0:
        return _rej("chain_max_depth_negative", "'max_depth' is negative")
    return None


class FakeOwner:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.socket_path = self.home / "run" / "engramd.sock"
        self.requests = []
        self._srv = None
        self._thread = None
        self._stop = threading.Event()
        self._handlers = []  # every handler thread started, so a test can wait for them to FINISH
        self._registered = registered_sql()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def start(self):
        self.socket_path.parent.mkdir(mode=0o700, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(self.socket_path))
        self._srv.listen(8)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._srv is not None:
            self._srv.close()
        self.socket_path.unlink(missing_ok=True)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            t = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            self._handlers.append(t)
            t.start()

    def join_handlers(self, timeout=5.0) -> bool:
        """Wait for every handler thread started so far; True when all have finished. A dying
        thread's `threading.excepthook` has run by the time its join returns, so a test reads
        the hook's record after this, not after a sleep (#3833)."""
        for t in list(self._handlers):
            t.join(timeout)
        return not any(t.is_alive() for t in self._handlers)

    def _handle(self, conn):
        try:
            conn.settimeout(2)
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            try:  # parsing: the real owner DROPS a malformed request (closed, no answer, not dispatched)
                request = json.loads(data.decode("utf-8").strip())
            except (json.JSONDecodeError, UnicodeDecodeError):
                return
            if not isinstance(request, dict):
                return
            self.requests.append(request)
            # Answering. Like the real owner (its `except Exception` wraps ALL of `_dispatch`), any
            # `Exception` -- an OSError included -- raised while answering is the typed
            # `internal_error`; a BaseException that is not an Exception is NOT caught (SystemExit /
            # KeyboardInterrupt propagate there too). Not a claim that nothing escapes the thread:
            # a pathological REQUEST (a RecursionError from deeply nested JSON, an oversized-integer
            # ValueError) still kills it, because the parse `try` above, like the real owner's,
            # catches only JSONDecodeError / UnicodeDecodeError. One departure, on the lenient side:
            # an unserialisable answer is an `internal_error` here (the real owner's `json.dumps`
            # sits outside its catch-all, so it dies there).
            try:
                payload = (json.dumps(self._answer(request)) + "\n").encode("utf-8")
            except Exception as exc:  # #3833
                payload = (json.dumps(_internal_error(exc)) + "\n").encode("utf-8")
            conn.sendall(payload)
        except OSError:
            pass  # the transport itself failing (recv, or the sendall above): closed, no answer
        finally:
            conn.close()

    def _answer_df(self, params) -> dict:
        refusal = df_refusal(params)
        if refusal is not None:
            return refusal
        db = self.home / "knowledge.db"
        try:  # #3833: a sqlite error (the connect included) is the real owner's `read_failed`
            conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                ddl = conn.execute(_DF_VOCAB_DDL_SQL).fetchall()
                if not ddl:
                    return _rej("vocab_table_absent", "nodes_fts_vocab is not in this store's sqlite_master")
                match = _DF_VOCAB_VARIANT_RE.search(_DF_SQL_COMMENT_RE.sub(" ", ddl[0][0] or ""))
                if match is None or match.group(1).lower() != "row":
                    return _rej("unsupported_vocab_variant", "nodes_fts_vocab is not an fts5vocab(..., 'row') table")
                rows = [list(r) for r in conn.execute(IDF_BATCH_SQL, (json.dumps(params["terms"]),))]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _read_failed(exc)
        return {"status": "ok", "result": rows}

    def _answer_chain(self, params) -> dict:
        import engram_core  # lazy: the test modules put src/engram on sys.path

        refusal = chain_refusal(params)
        if refusal is not None:
            return refusal
        depth = min(params["max_depth"], CHAIN_MAX_DEPTH_CAP)
        db = self.home / "knowledge.db"
        try:  # #3833: the connect is inside the guard (a missing store file fails THERE)
            conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                result = engram_core.generalization_chain(conn, params["node_id"], depth)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _read_failed(exc)
        if len('{"status": "ok", "result": ' + json.dumps(result) + "}") > CHAIN_RESULT_MAX_BYTES:
            return _rej("chain_result_too_large", "the chain is over the serialised-reply bound")
        return {"status": "ok", "result": result}

    def _answer(self, request: dict) -> dict:
        method = request.get("method")
        if method == "ping":
            return {"status": "ok", "result": "pong"}
        if method == "df":
            return self._answer_df(request.get("params"))
        if method == "chain":
            return self._answer_chain(request.get("params"))
        if method != "read":
            return {"status": "rejected", "reason": "unknown_operation",
                    "detail": f"fake owner serves ping/read/df/chain only, got {method!r}", "remedy": "n/a"}
        params = request.get("params") or {}
        sql = params.get("sql")
        if sql == IDF_BATCH_SQL:
            # The real owner drops a template over a virtual table (FTS5 vocab) at load
            # (logged as virtual_table_template) although the committed JSON still lists the
            # statement, so since #3753 the lookup at request time answers `refused_at_load`
            # with the original reason as detail (a statement never listed is still
            # `unregistered_template`, below); the IDF batch travels only as the typed `df` op.
            return {"status": "rejected", "reason": "refused_at_load",
                    "detail": "virtual_table_template",
                    "remedy": "use the typed df operation"}
        if sql not in self._registered:
            return {"status": "rejected", "reason": "unregistered_template",
                    "detail": "the statement is not in the committed read-template list",
                    "remedy": "register the template (tools/engramd_read_scan.py) and restart the owner"}
        db = self.home / "knowledge.db"
        try:  # #3833: a sqlite error (the connect included) is the real owner's `read_failed`
            conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                rows = [list(r) for r in conn.execute(sql, tuple(params.get("args") or ()))]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _read_failed(exc)
        return {"status": "ok", "result": rows}


# ---- the `snapshot` op (lifted from the #3872 and #2652 tests, engram-alpha#5063) ------------------------

class SnapshotOwner(FakeOwner):
    """FakeOwner + a `snapshot` op. `behavior` picks the answer:

    ok            a consistent copy at dest_path, answered {"dest_path": dest}
    drop_edges    like ok, but the copy lost every `edges` row (a faulty NEW side)
    corrupt       dest_path holds bytes that are not a database, answered ok
    truncated     a real copy cut to its first 600 bytes, answered ok
    empty_store   a real, healthy copy with every node deleted, answered ok
    indeterminate the copy written, then Rejected(deadline_exceeded, commit="indeterminate")
    garbage       an unrecognised status -> the client's Unavailable("protocol")
    drop          the connection closed with no answer (the client reads it as Unavailable(protocol))
    hang          the connection held open and silent (the client reads it as Unavailable(timeout) once its
                  own snapshot timeout passes: 35 s by default)
    other_dest    the copy written at dest_path, but the answer names a DIFFERENT path
    non_dict      the copy written, the answer's result is a string
    no_file       a well-formed answer, but nothing was written
    rejected      Rejected(some_reason)

    Records, per answered snapshot request: `snapshot_requests` (dest_path), `dest_dir_modes` (the mode of
    dest's directory), `written_sha256` (the hex digest of the file this fake wrote, None when it wrote
    none). `on_answer`, when set, is called with the dest path just BEFORE a success reply is sent (a test's
    ordering probe).
    """

    def __init__(self, home, behavior="ok"):
        super().__init__(home)
        self.behavior = behavior
        self.snapshot_requests = []
        self.dest_dir_modes = []
        self.written_sha256 = []
        self.on_answer = None

    def _copy(self, dest: str, *, drop_edges=False) -> None:
        src = sqlite3.connect((self.home / "knowledge.db").resolve().as_uri() + "?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
                if drop_edges:
                    dst.execute("DELETE FROM edges")
                    dst.commit()
            finally:
                dst.close()
        finally:
            src.close()

    def _handle(self, conn):
        # `drop` and `hang` need the transport, which FakeOwner._handle owns: peek at the request first.
        if self.behavior in ("drop", "hang"):
            try:
                conn.settimeout(2)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                request = json.loads(data.decode("utf-8").strip())
                self.requests.append(request)
                if request.get("method") == "snapshot":
                    self.snapshot_requests.append(request["params"]["dest_path"])
                    if self.behavior == "hang":
                        self._stop.wait(timeout=45)
                    return
                conn.sendall((json.dumps(self._answer(request)) + "\n").encode("utf-8"))
            except OSError:
                pass
            finally:
                conn.close()
            return
        super()._handle(conn)

    def _record_written(self, dest: str) -> None:
        import hashlib
        try:
            self.written_sha256.append(hashlib.sha256(Path(dest).read_bytes()).hexdigest())
        except OSError:
            self.written_sha256.append(None)

    def _answer(self, request):
        if request.get("method") != "snapshot":
            return super()._answer(request)
        dest = request["params"]["dest_path"]
        self.snapshot_requests.append(dest)
        self.dest_dir_modes.append(stat.S_IMODE(os.stat(os.path.dirname(dest)).st_mode))
        b = self.behavior
        if b == "garbage":
            return {"status": "bogus"}
        if b == "rejected":
            return {"status": "rejected", "reason": "snapshot_failed", "detail": "d", "remedy": "r"}
        if b == "no_file":
            return {"status": "ok", "result": {"dest_path": dest}}
        if b == "corrupt":
            Path(dest).write_bytes(b"this is not a sqlite database\n" * 40)
        elif b == "truncated":
            self._copy(dest)
            with open(dest, "r+b") as fh:
                fh.truncate(600)
        elif b == "empty_store":
            self._copy(dest)
            c = sqlite3.connect(dest)
            c.execute("PRAGMA foreign_keys=OFF")
            c.execute("DELETE FROM edges")
            c.execute("DELETE FROM edit_history")
            c.execute("DELETE FROM nodes")
            c.commit()
            c.close()
        else:
            self._copy(dest, drop_edges=(b == "drop_edges"))
            if b == "indeterminate":
                self._record_written(dest)
                return {"status": "rejected", "reason": "deadline_exceeded", "detail": "d", "remedy": "r",
                        "commit": "indeterminate"}
        self._record_written(dest)
        if self.on_answer is not None:
            self.on_answer(dest)
        if b == "other_dest":
            return {"status": "ok", "result": {"dest_path": dest + ".elsewhere"}}
        if b == "non_dict":
            return {"status": "ok", "result": "done"}
        return {"status": "ok", "result": {"dest_path": dest}}


class Spy:
    """Record, on THIS thread only (the in-process fake owner serves from other threads), every sqlite3
    connect and every builtins.open, plus every tempfile.mkdtemp result."""

    def __init__(self):
        self.connects, self.opens, self.mkdtemps = [], [], []
        self._thread = threading.get_ident()

    def install(self, monkeypatch):
        real_connect, real_dbapi, real_open, real_mkdtemp = (
            sqlite3.connect, sqlite3.dbapi2.connect, builtins.open, tempfile.mkdtemp)

        def conn_guard(real):
            def f(*a, **k):
                if threading.get_ident() == self._thread:
                    self.connects.append(str(a[0]) if a else "")
                return real(*a, **k)
            return f

        def open_guard(*a, **k):
            if threading.get_ident() == self._thread:
                self.opens.append(str(a[0]) if a else "")
            return real_open(*a, **k)

        def mkdtemp_guard(*a, **k):
            path = real_mkdtemp(*a, **k)
            if threading.get_ident() == self._thread:
                self.mkdtemps.append((path, k.get("dir"), k.get("prefix")))
            return path

        monkeypatch.setattr(sqlite3, "connect", conn_guard(real_connect))
        monkeypatch.setattr(sqlite3.dbapi2, "connect", conn_guard(real_dbapi))
        monkeypatch.setattr(builtins, "open", open_guard)
        monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp_guard)
        return self

    def connects_to(self, live: Path) -> list:
        needles = {str(live), str(live.resolve()), live.resolve().as_uri()}
        return [c for c in self.connects if any(n in c for n in needles)]


def live_connects(spy: "Spy", live: Path) -> list:
    """Every connect on the spy's thread whose target resolves (realpath, plain path / Path / `file:` URI,
    query string dropped) to the live store. Stricter than Spy.connects_to: no substring matching."""
    import urllib.parse
    want = os.path.realpath(str(live))
    hits = []
    for c in spy.connects:
        target = c
        if target.startswith("file:"):
            target = urllib.parse.unquote(urllib.parse.urlparse(target).path)
        if target and os.path.realpath(target) == want:
            hits.append(c)
    return hits
