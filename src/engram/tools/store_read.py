#!/usr/bin/env python3
"""Four typed reads of the live store, for the agent documents that used to open knowledge.db themselves
(#2652 unit 02: ledger rows 1 and 42), for the scripted installer's step-6 node count (#2652 unit 04: row 81) and
for the health exam's schema-version check (#2652 row 43).

    store_read.py ids --since <iso|""> [--db PATH]    the ids of the current, non-retracted observations
                                                      (observation_factual, observation_predictive) created at
                                                      or after --since, one per line, sorted ascending;
                                                      --since "" means the whole graph
    store_read.py axiom-count [--db PATH]             the number of axiom nodes (0 = an empty seed)
    store_read.py node-count [--db PATH]              the number of rows in `nodes` (0 = an empty store, which the
                                                      installer re-seeds); NOT axiom-count, which reads 0 for a
                                                      store that has nodes but no axioms
    store_read.py user-version [--db PATH]            the store's `PRAGMA user_version` (its schema version), one
                                                      integer; the health exam's schema check

There is no free SQL subcommand: exactly these four reads. The first three are each a literal statement registered
as a read template (tools/engramd_read_scan.config.json roots them), so the engramd owner admits them byte for byte.
user-version is the one read that goes through a typed owner method, `user_version`, and not a registered template
(`PRAGMA user_version` is not a SELECT): flag ON and a live owner, it is ONE `user_version` call, never the `read`
method. An owner that predates that method answers `unknown_operation`; that is refused (exit 3, "the owner predates
user_version; restart the owner") and never falls back to a direct open beside a live owner.

Which path a run takes (the install self-check's ruled shape, #4118), decided once and named on ONE stderr line:

  flag OFF (engramd.store_read_reads_via_owner written false in config.json: the opt-out; the flag is
  ON by default, #2652), or --db is not this home's store
                                       -> store_read: path=direct-ro (flag off or not this home's store)
  flag ON and the owner answers a ping -> store_read: path=owner
  flag ON and the ping is Unavailable with reason `down` (nothing is listening)
                                       -> store_read: path=direct-ro (owner down)
  flag ON and the ping fails any other way (rejected, malformed, timeout, busy, permission, ...), or the owner's read
  fails after a good ping              -> store_read: refused (<the owner's answer>), exit 3, and the store is
                                          never opened: no direct open beside a live owner

An owner socket path over the AF_UNIX limit is reason `path_too_long`, never `down` (#4868), so it is refused
like the rest: an owner started under a shorter spelling of the same ENGRAM_HOME (a symlink) can be live while
this spelling's socket path cannot be addressed.

A socket this caller may not reach (EACCES / EPERM before connect) is reason `permission` (#5164), never `down`: it
is refused too. Nothing is known about the owner (one may be live and writing the store), so the store is never
opened, and the refusal names the socket's permissions as the remedy; restarting the owner will not help.

The tool never writes: every direct open is `mode=ro`.

Exit codes: 0 ok; 1 the store path is not a usable store (missing, uncheckable, not a regular file, or a file
sqlite cannot read as a store; the class is named on stderr); 2 usage (argparse) or a RELATIVE ENGRAM_HOME;
3 the owner refused or its answer could not be used; 4 the store looks healthy but a read-only open cannot read it
(a WAL store whose folder the reader cannot write, or, on a build that raises CANTOPEN, a WAL store with no -shm
beside it: the cause is named on stderr; fix the folder or read through the owner first, and restore only if the
read still fails after that).

Stdlib only. Python 3.10+: the flag-ON path imports the runtime client, which needs 3.10 (the scripted
installer already refuses a python3 older than 3.10.7 before its step 6 calls node-count).
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

# Locate the shared tools helper (same pattern as tools/inspect_raw.py).
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import _owner_read as owner_read  # noqa: E402

FLAG_KEY = "store_read_reads_via_owner"
STORE_UNUSABLE_EXIT = 1
BAD_HOME_EXIT = 2
REFUSED_EXIT = 3
HEALTHY_UNREADABLE_EXIT = 4


class StoreReadOwnerError(Exception):
    """The owner could not give a read honestly (flag ON). Carries the helper's own wording."""


def _one_line(text) -> str:
    return " ".join(str(text).split())


def _say(message: str) -> None:
    sys.stderr.write("store_read: %s\n" % message)
    sys.stderr.flush()


def _spec(home: Path):
    return owner_read.OwnerReadSpec(
        flag_key=FLAG_KEY, error_cls=StoreReadOwnerError, home=home,
        never_empty="An unreadable store is a refusal here, never an empty id list or a zero count.")


def _open_ro(db_path):
    """The one direct open: read-only, the path percent-encoded so a `?` or `#` cannot read as a uri parameter."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5)


def _is_wal_store(db_path) -> bool:
    """True when the file's header says WAL (bytes 18 and 19 are both 2)."""
    try:
        with open(db_path, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return False
    return len(head) == 20 and head[18:20] == b"\x02\x02"


def unreadable_but_healthy(exc, db_path):
    """The one stderr line for a store that is probably healthy but a `mode=ro` open cannot read, else None.

    A WAL store needs its -wal/-shm beside it; a read-only open that cannot create them fails. Two shapes (measured):
    SQLITE_READONLY (base code 8, 1544 SQLITE_READONLY_DIRECTORY here) in a folder the reader cannot write, and
    SQLITE_CANTOPEN (14) where the build cannot create the -shm. 14 is NOT a permissions signal by itself (one build
    raises it in a writable folder too), so it counts only for a WAL header with no -shm beside the store.
    That -shm test does not apply to the READONLY shape: its evidence is the folder itself (os.access), so a stray
    -shm beside the store does not hide it.
    `sqlite_errorcode` exists only on Python 3.11+, so it is read with getattr and the message is the fallback."""
    code = getattr(exc, "sqlite_errorcode", None)
    message = str(exc)
    readonly = (code & 0xFF) == 8 if code is not None else message == "attempt to write a readonly database"
    cantopen = code == 14 if code is not None else message == "unable to open database file"
    if not (readonly or cantopen):
        return None
    store = Path(db_path)
    if not _is_wal_store(store):
        return None
    folder = store.resolve().parent
    if readonly:
        if os.access(folder, os.W_OK | os.X_OK):
            return None
        return ("%s: the folder %s cannot be written, and a WAL store needs its -wal/-shm beside it to be read; "
                "the store itself is not shown to be damaged" % (store, folder))
    if Path(str(store) + "-shm").exists():
        return None
    return ("%s: a read-only open could not create the -shm a WAL store needs beside it; "
            "the store itself is not shown to be damaged" % store)


def _decide(spec, db_path):
    """(mode, label, refusal): mode is "owner", "direct" or "refused". Decided once per run."""
    if not owner_read.flag_applies(spec, db_path):
        return "direct", "direct-ro (flag off or not this home's store)", None
    try:
        client = owner_read.import_runtime("engramd_client")
        result = client.read("ping", {}, timeout=spec.per_call, socket_path=client.socket_path_for_home(spec.home))
    except (Exception, SystemExit) as exc:  # client.read does not raise by contract; belt
        return "refused", None, "the owner could not be pinged (%s: %s)" % (type(exc).__name__, exc)
    if isinstance(result, client.Ok):
        return "owner", "owner", None
    if isinstance(result, client.Unavailable) and result.reason == "down":
        return "direct", "direct-ro (owner down)", None
    return "refused", None, str(owner_read.failure(spec, client, result))


# The three template statements. Each is a literal at its execute call so the read-template scanner registers it
# (tools/engramd_read_scan.config.json roots these three functions). `read_user_version` below is NOT one of them.
def read_ids(con, since):
    """The row-1 population: ids sorted ascending in Python. Both paths run the same statement."""
    rows = con.execute(
        "SELECT id FROM nodes WHERE is_current = 1 AND status != 'retracted' "
        "AND type IN ('observation_factual', 'observation_predictive') AND created_at >= ?",
        (since,),
    ).fetchall()
    ids = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 1 or not isinstance(row[0], str):
            raise ValueError("a row of the answer is not one id")
        ids.append(row[0])
    return sorted(ids)


def _one_integer(rows):
    if (not isinstance(rows, (list, tuple)) or len(rows) != 1 or not isinstance(rows[0], (list, tuple))
            or len(rows[0]) != 1 or isinstance(rows[0][0], bool) or not isinstance(rows[0][0], int)):
        raise ValueError("the answer is not one integer")
    return rows[0][0]


def read_axiom_count(con):
    """The row-42 count of axiom nodes."""
    return _one_integer(con.execute("SELECT COUNT(*) FROM nodes WHERE type='axiom'").fetchall())


def read_node_count(con):
    """The installer's row-81 count of all rows in `nodes`.

    On the direct path, a store with no `nodes` table (a zero-byte file, an aborted seed) counts 0: such a file is an
    empty store, and re-seeding it is what the installer has always done. That is the ONE read problem that yields 0.
    Every other failure raises, because 0 means re-seed, and a store we could not read must never be re-seeded over.
    Through the owner the same missing table is the owner's error, so it is a refusal (exit 3), never 0: the safe
    side."""
    try:
        rows = con.execute("SELECT COUNT(*) FROM nodes").fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: nodes":
            raise
        return 0
    return _one_integer(rows)


def read_user_version(con):
    """The row-43 schema version: one literal PRAGMA on the `mode=ro` open (the direct path only). Through the owner
    this read is the typed `user_version` method (`_owner_user_version`), not a template, so this function is
    deliberately not rooted in tools/engramd_read_scan.config.json."""
    return _one_integer(con.execute("PRAGMA user_version").fetchall())


def _owner_user_version(spec):
    """ONE typed `user_version` owner call (flag ON, the ping answered). Returns the int; every other answer is a
    StoreReadOwnerError (exit 3) and the store is never opened."""
    try:
        client = owner_read.import_runtime("engramd_client")
        result = client.read("user_version", {}, timeout=spec.per_call, socket_path=client.socket_path_for_home(spec.home))
    except (Exception, SystemExit) as exc:  # client.read does not raise by contract; belt
        raise StoreReadOwnerError("the owner could not be asked for user_version (%s: %s)" % (type(exc).__name__, exc))
    if isinstance(result, client.Ok):
        answer = result.result
        if (isinstance(answer, dict) and list(answer) == ["user_version"]
                and isinstance(answer["user_version"], int) and not isinstance(answer["user_version"], bool)):
            return answer["user_version"]
        raise StoreReadOwnerError("the owner's user_version answer is malformed: %r" % (answer,))
    if isinstance(result, client.Rejected) and result.reason == "unknown_operation":
        raise StoreReadOwnerError("the owner predates user_version; restart the owner")
    raise owner_read.failure(spec, client, result)


def _parser():
    p = argparse.ArgumentParser(prog="store_read.py", description="Four typed read-only reads of the ENGRAM store.")
    sub = p.add_subparsers(dest="cmd", required=True)
    ids = sub.add_parser("ids", help="ids of current non-retracted observations created at or after --since")
    ids.add_argument("--since", required=True, help='ISO timestamp; "" means the whole graph')
    ids.add_argument("--db", default=None, help="store path (default: $ENGRAM_HOME/knowledge.db)")
    cnt = sub.add_parser("axiom-count", help="the number of axiom nodes")
    cnt.add_argument("--db", default=None, help="store path (default: $ENGRAM_HOME/knowledge.db)")
    nodes = sub.add_parser("node-count", help="the number of rows in nodes (the installer's empty-store check)")
    nodes.add_argument("--db", default=None, help="store path (default: $ENGRAM_HOME/knowledge.db)")
    uv = sub.add_parser("user-version", help="the store's schema version (PRAGMA user_version); the one read that "
                                             "goes through a typed owner method, not a registered template")
    uv.add_argument("--db", default=None, help="store path (default: $ENGRAM_HOME/knowledge.db)")
    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        home = owner_read.engram_home()
    except ValueError as exc:
        _say(str(exc))
        return BAD_HOME_EXIT
    db_path = Path(args.db) if args.db else home / "knowledge.db"
    spec = _spec(home)
    mode, label, refusal = _decide(spec, db_path)
    if mode == "refused":
        _say("refused (%s)" % _one_line(refusal))
        return REFUSED_EXIT
    con = None
    try:
        if mode == "owner" and args.cmd == "user-version":
            value = _owner_user_version(spec)  # the typed method: no reader, no template, no store open
            _say("path=%s" % label)
            print(value)
            return 0
        if mode == "owner":
            con = owner_read.open_reader(spec, db_path, use_owner=True)
        else:
            owner_read.check_store_path(db_path)  # a FIFO is refused here, never opened
            con = _open_ro(db_path)
        _say("path=%s" % label)
        if args.cmd == "ids":
            for one in read_ids(con, args.since):
                print(one)
        elif args.cmd == "axiom-count":
            print(read_axiom_count(con))
        elif args.cmd == "user-version":
            print(read_user_version(con))
        else:
            print(read_node_count(con))
    except StoreReadOwnerError as exc:
        _say("refused (%s)" % _one_line(exc))
        return REFUSED_EXIT
    except ValueError as exc:
        _say("refused (the owner's answer is malformed: %s)" % _one_line(exc))
        return REFUSED_EXIT
    except (owner_read.StoreUnusable, FileNotFoundError) as exc:
        _say("%s: %s" % (type(exc).__name__, _one_line(exc)))
        return STORE_UNUSABLE_EXIT
    except sqlite3.Error as exc:
        healthy = unreadable_but_healthy(exc, db_path) if mode == "direct" else None
        if healthy is not None:
            _say(healthy)
            return HEALTHY_UNREADABLE_EXIT
        _say("%s: %s does not read as a store (%s)" % (type(exc).__name__, db_path, _one_line(exc)))
        return STORE_UNUSABLE_EXIT
    finally:
        if con is not None:
            con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
