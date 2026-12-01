#!/usr/bin/env python3
"""By-hand control for snapshot jobs the worker set aside (#4960).

When the snapshot worker cannot commit one job but a newer job commits fine, it sets the failing
job aside: the job stays in the queue as a record, its snapshot is kept as
``db-backup/.pending/set-aside-<turn>-<seq>.db``, and the git history has a gap at that
checkpoint (the commit that landed names it in a ``Skips-set-aside:`` line). The gap is reported
on every session start and in the nap and sleep records until a person decides about it.

  list                      each set-aside job: turn, seq, date, reason, snapshot file
  discard TURN SEQ --yes    ask the worker to forget the job and delete its kept snapshot

Retry is not built. The design offered "retry now" only while no later job has committed since
the set-aside. A job is set aside only when the next, newer job commits, so that condition never
holds; the tool offers discard only. Committing the older snapshot on top of newer commits would
rewind knowledge.sql at HEAD to an older graph.

``discard`` shows the reason and the snapshot's date first, and acts only with ``--yes``: run it
after reading the reason, and with the user's yes. It writes ONE file, the request
``db-backup/.pending/discard-<turn>-<seq>.request``, and nothing else: the running snapshot worker
acts on the request at its next wake, under its own lock, so the queue never has two writers.
With no worker running the request waits for the next start.

Stdlib only. Exit codes: 0 done, 1 nothing to act on, 2 refused or unreadable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.append(_PKG_ROOT)

import engram_snapshot_backlog  # noqa: E402


def _home(arg) -> str:
    if arg:
        return arg
    import engram_home_resolver  # noqa: E402 - the one resolver (raw-home-read gate, #3863)

    return str(engram_home_resolver.engram_home())


def _describe(rec: dict) -> str:
    return (f"turn {rec['turn']} seq {rec['seq']}: set aside, checkpoint of {rec.get('date', 'unknown date')}; "
            f"reason: {rec['reason']}; snapshot: {rec.get('snapshot')}")


def _records(home: str):
    r = engram_snapshot_backlog.read_backlog(home)
    return r, (r.get("set_aside") or [])


def cmd_list(args) -> int:
    r, records = _records(_home(args.home))
    if r["status"] == "unreadable":
        print(r["line"], file=sys.stderr)
        return 2
    if not records:
        print("no set-aside snapshot jobs")
        return 0
    for rec in records:
        print(_describe(rec))
    return 0


def cmd_discard(args) -> int:
    home = _home(args.home)
    r, records = _records(home)
    if r["status"] == "unreadable":
        print(r["line"], file=sys.stderr)
        return 2
    rec = next((x for x in records if (x["turn"], x["seq"]) == (args.turn, args.seq)), None)
    if rec is None:
        print(f"no uncleared set-aside job turn {args.turn} seq {args.seq}", file=sys.stderr)
        return 1
    print(_describe(rec))
    if not args.yes:
        print("Not discarding: read the reason above, then re-run with --yes (and the user's yes) "
              "to request the discard.", file=sys.stderr)
        return 2
    pending = Path(home) / "db-backup" / ".pending"
    if not pending.is_dir():
        print(f"no pending directory at {pending}", file=sys.stderr)
        return 2
    req = pending / f"discard-{args.turn}-{args.seq}.request"
    tmp = pending / (req.name + ".tmp")
    import engram_regular_io  # noqa: E402 - stdlib-only strict write (#4380): never truncates through a link
    engram_regular_io.write_regular_bytes_synced(
        str(tmp), json.dumps({"turn": args.turn, "seq": args.seq, "requested_at": time.time()}).encode("utf-8"))
    os.replace(str(tmp), str(req))
    print(f"discard requested ({req.name}); the snapshot worker acts on it at its next wake")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="List or discard snapshot jobs the worker set aside (#4960).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="list set-aside jobs")
    p_list.add_argument("--home", default=None, help="ENGRAM home (default: the resolved ENGRAM_HOME)")
    p_list.set_defaults(fn=cmd_list)
    p_dis = sub.add_parser("discard", help="request the discard of one set-aside job")
    p_dis.add_argument("turn", type=int)
    p_dis.add_argument("seq", type=int)
    p_dis.add_argument("--yes", action="store_true", help="act (after reading the reason)")
    p_dis.add_argument("--home", default=None, help="ENGRAM home (default: the resolved ENGRAM_HOME)")
    p_dis.set_defaults(fn=cmd_discard)
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
