#!/usr/bin/env python3
"""The health exam's FTS ranking-path check (Step 5.5), run as a tool instead of a pasted snippet that opens the
live store itself (#2652 ledger row 44).

    fts_integrity_check.py [--db PATH]

It runs `engram_backup.check_fts_integrity` (a full-vocabulary sweep, `probe_k=None`) with a 30 second limit and
prints that function's answer dict on stdout. It never writes the store.

Which route a run takes (decided once, named on ONE stderr line `fts_integrity_check: path=...`):

  flag OFF (engramd.fts_integrity_reads_via_owner, default OFF), or --db is not this home's store
        -> path=direct-ro: ONE `mode=ro` open of the store, as the exam always did, plus the limit.
           That open can leave two sidecar files beside a closed WAL store; one note line says so.
  flag ON and the owner answers a ping
        -> path=owner-snapshot: the owner writes one quiesced snapshot into a fresh private (0700) temp
           directory made here, the check runs on that snapshot opened `mode=ro`, and the directory is removed
           on every Python-level exit (a return or an exception). A signal that ends the process without
           unwinding (SIGKILL, or SIGTERM with its default disposition) can leave that private directory and
           its snapshot behind. The live store is never opened on this route.
  flag ON and the ping is Unavailable with reason `down`
        -> `SKIP fts-integrity: owner down; a direct read waits on the maintainer's owner-down slot`.
           (The design is a direct `mode=ro` read when the owner is down, but the slot is the maintainer's call;
           this branch changes when he names it.)
  flag ON and the ping is Unavailable with reason `permission` (#5164: this process cannot reach the owner's socket)
        -> `SKIP fts-integrity: owner socket not reachable (permission); ...` with the permission remedy, the same
           exit code as `down` (nothing reached the owner, the store was not read). It is NOT `down`: an owner may
           be live, so nothing here says a direct read is safe, and it is not `inconclusive`: nothing was sent.
  flag ON and anything else (a rejected or malformed ping, any other Unavailable reason, a snapshot that is
  indeterminate, refused or malformed)
        -> `SKIP fts-integrity: owner state inconclusive (<reason>)`. The store is never opened.

No route copies the store file: the snapshot is the owner's, and a file that is possibly partial is never opened.

Exit codes: 0 ok; 1 mismatch (confirmed ranking-path damage); 2 usage (argparse) or a RELATIVE ENGRAM_HOME;
3 partial (an unknown: unprobed terms, or the time limit); 4 unavailable (the probe could not run at all,
or the tool hit an unexpected error: one `fts_integrity_check: <Class>: <message>` stderr line, never exit 1);
5 SKIP (the store was not read; NOT a pass); 6 the store path is not a usable store.

Stdlib only; the owner routes import the runtime client, which needs Python 3.10.
"""

import argparse
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

# Locate the shared tools helper (same pattern as tools/store_read.py).
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import _owner_read as owner_read  # noqa: E402

FLAG_KEY = "fts_integrity_reads_via_owner"
TIME_LIMIT_S = 30
OK_EXIT = 0
MISMATCH_EXIT = 1
BAD_HOME_EXIT = 2
PARTIAL_EXIT = 3
UNAVAILABLE_EXIT = 4
SKIP_EXIT = 5
STORE_UNUSABLE_EXIT = 6

SIDECAR_NOTE = ("note: a read-only open of a closed WAL store may create a 0-byte -wal and a 32 KiB -shm beside it "
                "(measured on SQLite 3.49.1; other builds may differ); they carry no data and need no cleanup")
SKIP_DOWN = "SKIP fts-integrity: owner down; a direct read waits on the maintainer's owner-down slot"
SKIP_PERMISSION = ("SKIP fts-integrity: owner socket not reachable by this process (permission); %s"
                   % owner_read.PERMISSION_REMEDY)


class FtsOwnerError(Exception):
    """The owner could not give a snapshot honestly (flag ON). Carries the helper's own wording."""


def _one_line(text) -> str:
    return " ".join(str(text).split())


def _say(message: str) -> None:
    sys.stderr.write("fts_integrity_check: %s\n" % message)
    sys.stderr.flush()


def _spec(home: Path):
    return owner_read.OwnerReadSpec(
        flag_key=FLAG_KEY, error_cls=FtsOwnerError, home=home,
        never_empty="An unreadable store is a SKIP here, never a pass.")


def _skip_inconclusive(reason) -> int:
    print("SKIP fts-integrity: owner state inconclusive (%s)" % _one_line(reason))
    return SKIP_EXIT


def _open_direct(db_path):
    """The one direct open: read-only, the path percent-encoded so a `?` or `#` cannot read as a uri parameter."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5)


def _open_snapshot(snapshot_path):
    """The owner's snapshot, read-only. Never the live store."""
    return sqlite3.connect(Path(snapshot_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def _ping(spec):
    """("ok", None) | ("down", None) | ("permission", None) | ("inconclusive", reason). The ping is the only thing
    asked of the owner before a snapshot; any answer but Ok, Unavailable(down) or Unavailable(permission, #5164:
    this process cannot reach the socket, nothing was sent) is inconclusive."""
    try:
        client = owner_read.import_runtime("engramd_client")
        result = client.read("ping", {}, timeout=spec.per_call, socket_path=client.socket_path_for_home(spec.home))
    except (Exception, SystemExit) as exc:  # client.read does not raise by contract; belt
        return "inconclusive", "the owner could not be pinged: %s" % type(exc).__name__
    if isinstance(result, client.Ok):
        return "ok", None
    if isinstance(result, client.Unavailable):
        if result.reason == "down":
            return "down", None
        if result.reason == "permission":
            return "permission", None
        return "inconclusive", result.reason or "unavailable"
    return "inconclusive", getattr(result, "reason", None) or type(result).__name__


def _report(result) -> int:
    print(result)
    status = result.get("status") if isinstance(result, dict) else None
    return {"ok": OK_EXIT, "mismatch": MISMATCH_EXIT, "partial": PARTIAL_EXIT,
            "unavailable": UNAVAILABLE_EXIT}.get(status, UNAVAILABLE_EXIT)


def _check(con) -> int:
    engram_backup = owner_read.import_runtime("engram_backup")
    return _report(engram_backup.check_fts_integrity(con, probe_k=None, time_limit_s=TIME_LIMIT_S))


def _run_direct(db_path, label) -> int:
    try:
        owner_read.check_store_path(db_path)  # a FIFO is refused here, never opened
        con = _open_direct(db_path)
    except (owner_read.StoreUnusable, FileNotFoundError, sqlite3.Error) as exc:
        _say("%s: %s" % (type(exc).__name__, _one_line(exc)))
        return STORE_UNUSABLE_EXIT
    _say("path=%s" % label)
    _say(SIDECAR_NOTE)
    try:
        return _check(con)
    finally:
        con.close()


def _run_snapshot(spec) -> int:
    private = Path(tempfile.mkdtemp(prefix="fts-integrity-"))  # mkdtemp: mode 0700
    try:
        dest = private / "snapshot.db"
        try:
            owner_read.snapshot(spec, dest)
        except FtsOwnerError as exc:
            return _skip_inconclusive("snapshot: %s" % _one_line(str(exc).split(";", 1)[0]))
        con = _open_snapshot(dest)
        _say("path=owner-snapshot")
        try:
            return _check(con)
        finally:
            con.close()
    finally:
        shutil.rmtree(private, ignore_errors=True)


def _parser():
    p = argparse.ArgumentParser(prog="fts_integrity_check.py",
                                description="FTS ranking-path integrity check of the ENGRAM store (read-only).")
    p.add_argument("--db", default=None, help="store path (default: $ENGRAM_HOME/knowledge.db)")
    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)  # argparse's own SystemExit (usage, exit 2) passes through
    try:
        return _main(args)
    except Exception as exc:  # anything unhandled must not read as exit 1, which means confirmed damage
        _say("%s: %s" % (type(exc).__name__, _one_line(exc)))
        return UNAVAILABLE_EXIT


def _main(args) -> int:
    try:
        home = owner_read.engram_home()
    except ValueError as exc:
        _say(str(exc))
        return BAD_HOME_EXIT
    db_path = Path(args.db) if args.db else home / "knowledge.db"
    spec = _spec(home)
    if not owner_read.flag_applies(spec, db_path):
        return _run_direct(db_path, "direct-ro (flag off or not this home's store)")
    state, reason = _ping(spec)
    if state == "down":
        print(SKIP_DOWN)
        return SKIP_EXIT
    if state == "permission":
        print(SKIP_PERMISSION)
        return SKIP_EXIT
    if state != "ok":
        return _skip_inconclusive(reason)
    return _run_snapshot(spec)


if __name__ == "__main__":
    sys.exit(main())
