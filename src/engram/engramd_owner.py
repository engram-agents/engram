"""EngramdOwner -- the owner process skeleton (#2652 Phase-1 Unit 3, issue #3096).

One process per seat holds the only open handle on `knowledge.db`; this
build adds NO domain operations -- no `create_node`, no `retract`, nothing
manager/domain-engine shaped. It is the skeleton: start up, own the AF_UNIX
socket, answer the U1 handshake (a contract-version check on every
request, per `src/engram/engramd_client.py`), answer `ping`, serve
`snapshot()`. Nothing calls this owner yet; U1's client library is the
only thing that speaks its wire protocol, and even that isn't wired to any
real caller yet -- see `tests/test_engramd_owner.py` for the fixtures that
exercise this module directly, standing in for the not-yet-built callers.

Full design context: docs/internal/2652-engrammanager-design.md SS3 ("The ownership
shape") and SS5 ("Rider 2 -- what a caller sees when the owner is down").

## What this deliberately is NOT (out of scope for this build)

- Supervision per platform (systemd --user / launchd) -- a later unit's
  call, per the design doc SS7. This module is a plain Python process; it
  does not write service files or register itself with anything.
- Typed writes of any kind -- no manager, no domain engines, no cascade.
  (Historical U3 scope. #3822 / U11 added the owner's first write, the typed
  `use_reward` op: see "The owner's first write" below `_use_reward_param_refusal`
  and docs/internal/2652-migration-ledger.md section 6. Still no generic write verb.)
- Wiring any real caller (hooks, the MCP server, viz, ...) to this owner.
  It exists standalone.

## Wire protocol -- speaks U1's contract, does not redefine it

See `src/engram/engramd_client.py`'s own module docstring for the full wire
shape (newline-delimited JSON over AF_UNIX/SOCK_STREAM; two response
states, `ok`/`rejected` -- `unavailable` is purely the CLIENT's own
conclusion and is never sent by this module). This module calls
`engramd_client.check_contract_version()` directly on every request rather
than reimplementing version comparison (docs/internal/2652-engrammanager-design.md
SS5.3), and reuses `engramd_client.CONTRACT_VERSION` and
`engramd_client.DEFAULT_SOCKET_NAME` as the single shared source of truth
for those values -- see "Socket path resolution" below for why this
module does NOT import `engramd_client`'s private `_resolve_socket_path`.

## Lifecycle -- mirrors engram-surface-daemon.py's socket-lifecycle SHAPE

`src/engram/hooks/claude/engram-surface-daemon.py` is the in-repo precedent
this module's startup/shutdown mirrors (a different daemon, the same
lifecycle shape): a pidfile plus a confirmably-alive check via
`os.kill(pid, 0)` (contract items 1+2), an ownership flag
(`_bound_socket`) gating whether cleanup may unlink the socket, signal
handlers calling one `cleanup()` function (contract item 6), and a
thread-per-connection accept loop with `server.settimeout()` on the
LISTENING socket for periodic shutdown checks. One deliberate departure
from that precedent: on finding a confirmably-live prior owner, this
module RAISES (`OwnerAlreadyRunning`) and the caller decides what to do,
rather than the surface daemon's own `sys.exit(0)` -- issue #3096's
contract item 1 asks for a non-zero exit ("refuses to start with a clear
error and exit non-zero"), the opposite of the surface daemon's soft
back-off; `main()` below is what turns that exception into `sys.exit(1)`
for the real process entry point, while tests can assert on the exception
directly.

A pidfile path that exists and is not a regular file (FIFO, symlink,
directory) is refused the same way (#3768): `OwnerPidfileNotRegular`, and
`main()` returns `EXIT_PATH_NOT_REGULAR` (4), distinct from 1 and from
`EXIT_DISPLACED` (3). A store path that is not a regular file is refused with
the same code (`OwnerStorePathNotRegular`): retrying cannot fix a planted path.

## Exit codes (the full map; `_REFUSAL_EXIT` is the table `main()` reads)

0 clean stop. 1 OwnerAlreadyRunning and the socket/seat refusals. 3 EXIT_DISPLACED. 4 EXIT_PATH_NOT_REGULAR (a
planted path or an unusable maintenance-lock directory; the only code the supervisor does not retry). 5
EXIT_STORE_BEHIND_SCHEMA (the store is absent, not an ENGRAM store, unreadable, or behind with the flag OFF). 6
EXIT_STORE_MAINTENANCE (an offline repair holds the maintenance lock). 7 EXIT_SETUP_FAILED (S-2, #2652: with
`engramd.setup_via_owner` ON the owner's own one-time setup failed: the pre-migration backup, a migration rung or
the setup lock). 5, 6 and 7 are retried without bound, with back-off, because their causes can be transient.

## Socket path resolution -- replicated, not shared; the "never modify
## engramd_client.py" note below is U3's OWN historical scope bound, now
## superseded for the socket-path constant specifically (#3194)

`engramd_client._resolve_socket_path()` is private and this module does
NOT import it, nor does it drop the leading underscore in
`engramd_client.py` to make it a shared public helper (an option the U3
fairy spec explicitly offered as "your call") -- U3's own spec's "Scope
bounds" section said plainly "never modify it", which was the harder
constraint at the time and won. `_resolve_engram_home()` below replicates
`_resolve_socket_path()`'s exact ENGRAM_HOME-with-tilde-fallback logic
instead of importing it.

**#3194 (P1-U4a, the socket permission layer) is a deliberate, narrow
exception to that note, ruled by Borges on issue #3194's comment thread:**
editing `engramd_client.py`'s socket-path *constant* is in-scope for the
permission layer, since the socket's location is part of the permission
model -- there is no deployed caller of either module yet, so moving the
constant costs nothing. This module still does not import the private
`_resolve_socket_path()` function itself; it imports the two now-public
constants (`ec.SOCKET_DIR_NAME`, `ec.DEFAULT_SOCKET_NAME`) and composes
them the same way `_resolve_socket_path()` does, keeping the "run"
subdirectory name single-sourced in `engramd_client.py` rather than
duplicated here as a second string literal.

## Per-request deadline -- mirrors engramd_client._arm_timeout_or_unavailable,
## applied to the READ side instead

Contract item 8 requires an end-to-end deadline per request, measured from
ACCEPT, not per-recv -- the mirror image of the bug U1's own round 5 fixed
client-side (docs/internal/2652-engrammanager-design.md SS5.1: "a per-operation
timeout restarts on every byte, so a peer that trickles data never trips
it"). `_read_request_line()` below computes `deadline` once per
connection (at accept) and recomputes `remaining = deadline -
time.monotonic()` before EVERY blocking `conn.recv()`, re-arming
`conn.settimeout(remaining)` with that fresh value each time -- exactly
`engramd_client._arm_timeout_or_unavailable`'s own technique, mirrored
server-side. A single `conn.settimeout(bound)` set once outside the loop
does NOT satisfy this (see that function's own docstring for why
recomputing alone, without re-arming, still under-specifies).

Thread-per-connection (one thread per accepted connection) is this
module's answer to contract item 9 ("one slow client does not block
another") -- concurrency, not a bounded-wait argument; the design doc's
own item 9 asks the build to say which.

## Per-request deadline, round 2 -- the deadline now covers DISPATCH/
## EXECUTION too, not only frame acquisition and response delivery (#3194
## round 2, Borges's designer ruling on issue #3194's comment thread,
## following Mira's security pre-review finding)

The paragraph above (and tests 8/9/16 in tests/test_engramd_owner.py)
covers only the READ side: `_read_request_line()`'s per-recv re-arming.
Round 1 of #3194 left a real gap Mira's pre-review found: `_dispatch()`
ran SYNCHRONOUSLY with no deadline awareness at all, and the deadline was
only re-checked AFTER it returned. `snapshot()`'s single call to
`sqlite3.Connection.backup()` ran to completion under `_owner_lock`, held
for the whole call -- an overrun request didn't just reply late, it held
the lock past the deadline and blocked every OTHER request needing it
(today: only another `snapshot`). That is the same denial-of-service
shape item 9 exists to prevent, just triggered by slow EXECUTION instead
of a slow peer.

Borges's ruling (contract text, restated here so the mechanism and its
justification live in one place): every client-facing method now runs
under the request's deadline through execution, not only through framing;
the budget MAY differ by method, chosen once the method is parsed
(`_handle_connection()` recomputes `deadline` as `accept_time +
self.snapshot_request_deadline` for `method == "snapshot"` specifically,
never resetting the anchor -- `accept_time`, not "now"); and when
execution passes the deadline, the owner stops the WORK, not just the
wait: `_handle_snapshot()`'s `progress` callback (passed to
`sqlite3.Connection.backup(dest_conn, pages=SNAPSHOT_BACKUP_STEP_PAGES,
progress=..., sleep=0)`) raises `_SnapshotDeadlineExceeded` once
`time.monotonic()` passes the snapshot EXECUTION deadline (the possibly
method-extended request deadline minus `SNAPSHOT_RESPONSE_RESERVE`); the
`with self._owner_lock:` block's own `__exit__` is what guarantees the
lock is released on that exception (no second, hand-rolled release path
-- see `_handle_snapshot`'s own docstring), and the aborted call's partial
destination file is explicitly unlinked before a `{"status": "rejected",
"reason": "deadline_exceeded", ...}` wire dict is returned. Round 6
(#3194) split the budget so that dict normally DOES reach the client:
`snapshot()` stops executing `SNAPSHOT_RESPONSE_RESERVE` seconds before the
request deadline, so its timeout response is composed with the reserve still
in hand. The post-dispatch `remaining <= 0` send gate is unchanged and still
drops a response composed after the request deadline (a scheduler stall past
the reserve), which a snapshot() client reads as `Unavailable` ==
INDETERMINATE -- see `_handle_snapshot()`'s docstring.

`SNAPSHOT_REQUEST_DEADLINE` (30s default) exists because
`DEFAULT_REQUEST_DEADLINE` (5s) is not a realistic backup budget for a
real `knowledge.db` -- "no budget for internal operations" was
explicitly ruled out as an allowed value. See
tests/test_engramd_owner.py Test 19 for the discriminating mutations
(deadline-coverage: revert to synchronous unbounded dispatch, test 19
must go red while 8/9/16 stay green; lock-leak: abort but skip the
`_owner_lock` release, a FOLLOW-UP snapshot -- not a `ping`, which never
takes this lock -- must then fail/hang).

## Two connections, not one (#2652 Phase-1 Unit 4b, issue #3195)

Per Mira's ruling in revision 5 of docs/internal/2652-security-slice-design.md SS3.1
("(b), two connections inside the one owner process"), this module holds
TWO sqlite3 connections against the same `store_path`, never one:

- `self._owner_conn` (was `self._store_conn` in U3) -- owner-internal.
  Serves `snapshot()` and any future owner-internal operation. Client SQL
  never dispatches onto it. Its authorizer (`_owner_internal_authorizer`
  below) is deliberately PERMISSIVE, set explicitly rather than left
  authorizer-less -- a placeholder for future owner-internal operations
  that may need one, not a security boundary. **Not currently exercised
  by any test**: `snapshot()`'s `.backup()` call never consults an
  authorizer at all (measured; see "A measured, load-bearing surprise"
  below), so this authorizer's own behavior is unfalsifiable by any test
  in this build. (An earlier draft of this comment claimed the opposite
  -- that this authorizer exists "for testability" -- which Mira's
  review of PR #3221 measured false: removing the `set_authorizer` call
  entirely leaves every test green. See
  docs/internal/2652-security-slice-design.md SS3.1 revision 6.)
- `self._client_read_conn` -- the permanently restrictive connection.
  Its authorizer (`_client_read_authorizer` below) is the measured
  baseline floor (SS3.1, SS4) and is set ONCE at connection-open time in
  `start()`, never swapped, toggled, or reset for any operation. **No
  operation in this build dispatches a client SQL statement onto this
  connection yet** -- that is U4c's job (the read-template registry) and
  U4d's (wiring real clients). This build's job is the plumbing: the
  connection exists, its authorizer is correct and tested
  (`_ClientReadGate` below is the structurally-isolated object a future
  client-facing read would call through), and nothing in `_dispatch()`
  reaches it.

## A measured, load-bearing surprise: `sqlite3.Connection.backup()` never
## invokes the authorizer, on either side, at all

Measured directly (see the PR body / fairy handoff for the full probe):
with a DENY-ALL authorizer set on the source connection, `.backup()` still
completes successfully with every row copied, and the authorizer callback
is invoked ZERO times. This holds on both Python 3.9/sqlite 3.54.0 and
Python 3.12/sqlite 3.53.4 -- it is the C-level backup API bypassing SQL
statement preparation entirely (the authorizer fires only from
`sqlite3_prepare`), not a version artifact. Consequence: denying
`SQLITE_TRANSACTION` (or anything else) on `_owner_conn`'s authorizer has
NO EFFECT on `_handle_snapshot()`'s current bare-`.backup()`-call shape --
the snapshot succeeds regardless of what the authorizer says, because
`.backup()` never asks it anything. This is flagged prominently in the
fairy handoff as a spec/reality mismatch for test 17's literal mutation,
per this build's escape valve, rather than silently worked around by
adding new SQL-statement scope this unit's spec explicitly says does not
apply to this file.

## Resource bounds on the client-read connection (SS4: three axes, no one
## of them sufficient alone)

`_arm_read_deadline()` below installs a `progress_handler` that aborts
once a caller-supplied ABSOLUTE `time.monotonic()` deadline has passed --
bounding VM-instruction cost. `CLIENT_READ_LIMIT_LENGTH`, set via
`conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, ...)` in `start()`, bounds the
size of any single string/blob/row -- independently of the progress
handler, which does not see allocation at all (SS4's own zeroblob
control, reproduced in this build's test 19). The THIRD axis -- one
end-to-end request deadline covering wall clock across framing and
execution -- is U4a's (issue #3194 / PR #3201), not built here: no client
dispatch operation exists yet to enforce it against.  `_arm_read_deadline`
is designed so that whichever deadline U4a eventually computes can be
passed straight through as its `deadline` parameter -- the mechanism does
not care where the number came from, and must never own an independent
timer or module constant in its place.
"""

from __future__ import annotations

import base64
import bisect
import contextlib
import copy
import errno
import hashlib
import itertools
import json
import logging
import math
import os
import platform
import queue
import re
import selectors
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import resource
except ImportError:  # no per-thread usage then: the split falls back to time.thread_time
    resource = None

from engram_checkpoint_log import last_checkpoint_timestamp as _last_checkpoint_timestamp
import engram_build_identity
import engram_home_resolver
import engram_pidfile
import engram_moment_cursor as emc
import engram_restamp as er
import engram_walguard
import engramd_client as ec
import engramd_ledger as lg
import engramd_read_registry as rr
from engram_regular_io import (
    NotRegularFile,
    StoreNotAStore,
    StoreUncheckable,
    check_store_path,
    describe_file_kind,
    read_regular_text,
    write_pidfile,
)

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

# The pidfile name and the argv marker live in the client (#3707: the client
# reads the pidfile on a Darwin refused connect() and never imports the owner);
# aliased here so existing owner code and tests keep their names.
DEFAULT_PID_NAME = ec.DEFAULT_PID_NAME
_PIDFILE_PROGRAM_MARKER = ec.PIDFILE_PROGRAM_MARKER

# #3240 item 2: exit status of an owner that shut down on a DISPLACED
# substrate (its -wal/-shm fds no longer match the files on disk). Distinct
# from 0 (healthy) and 1 (OwnerAlreadyRunning) so a supervisor can tell a
# displaced exit from a clean one. main() ends the process with os._exit(
# EXIT_DISPLACED) on this path -- see main() for why finalization is skipped.
EXIT_DISPLACED = 3

# #3768, #3753: exit status of an owner that REFUSED TO START because its pidfile path
# or its store path exists and is not a regular file (FIFO, symlink, directory,
# socket, device, ...), or (#3882) the store-maintenance lock directory
# (`<store>.maint.lockdir`) is unusable: a planted symlink or non-directory, a foreign
# owner, a mode that cannot be tightened, permission denied or a read-only filesystem creating it, or
# any other unrecognised error (fail closed; the message names the errno). A resource error
# (EMFILE, ENFILE, ENOSPC, ENOLCK, EAGAIN on create/open) is NOT this: it is exit 6.
# Retrying cannot fix a planted path, so the unit does not restart it. For the pidfile it is its own code, not the surface daemon's
# run-without-pidfile fallback: the owner's pidfile carries liveness, so an owner
# without one reads as down while it holds the socket. main() returns it (nothing
# was bound or left behind).
EXIT_PATH_NOT_REGULAR = 4
# #3753: exit status of an owner that refused to start because the store is BEHIND the
# schema this code was written against (no knowledge.db, or PRAGMA user_version below
# engram_core.LATEST_SCHEMA_VERSION). Distinct from 0/1/3/4 so a supervisor and the log can
# tell it from "another owner holds the seat" (1), "displaced" (3) and "a pidfile or store
# path is not a regular file" (4). Non-zero, so Restart=on-failure / launchd retry it: the usual cause is the
# first migration not having run yet. It is 5, NOT 2: CPython itself exits 2 when it cannot
# open the script it was asked to run (`python /nonexistent/x.py`, i.e. a deleted
# ExecStart), so a unit's exit table would read that as "store behind schema". A refusal
# code must not share a value with the interpreter's own failure codes (1 and 2); 1 stays
# only as OwnerAlreadyRunning's historic code (main() returns the literal).
EXIT_STORE_BEHIND_SCHEMA = 5
# #3882 (U19 of #2652): exit status of an owner that refused to start because the store-maintenance
# lock (`<store>.maint.lockdir`) is held by something other than an owner: an offline repair tool is
# running against the store, or the lock directory hit a transient resource error (the retryable errno
# set in engram_core); a lock directory that is unusable for a cause a retry cannot clear is exit 4, above. Distinct from
# 0/1/3/4/5 so a supervisor and the log can tell it apart. Non-zero and not in RestartPreventExitStatus, so
# Restart=on-failure / launchd retry it with back-off: the repair ends, the lock drops, the owner starts.
# A held lock whose holder file says `owner` is OwnerAlreadyRunning (exit 1) instead; a holder that has
# the lock but has not written its holder file yet reads as unreadable and gets 6, and the retry then
# sees the role (the flock stays the only exclusion; the file only chooses the message and the code).
EXIT_STORE_MAINTENANCE = 6
# S-2 (#2652): exit status of an owner that ran the store's one-time setup itself
# (`engramd.setup_via_owner` ON) and left the store behind this code's schema: the pre-migration backup
# failed (no rung ran) or a migration rung raised. Distinct from 5 (the store was behind and the owner
# did NOT try to migrate it). Non-zero and not in RestartPreventExitStatus, so Restart=on-failure / launchd
# retry it with back-off, as for 5 and 6: the cause (a full disk, a locked store, a rung's bug fixed by an
# upgrade) is one a retry or an upgrade can clear, and the store is untouched past the failed step.
EXIT_SETUP_FAILED = 7
# The full exit-code map of this service (one line each; `_REFUSAL_EXIT` is the table the code reads):
#   0  clean stop.
#   1  OwnerAlreadyRunning, and every refusal of the socket/seat family (path too long, TCC home, ACL, platform).
#   3  EXIT_DISPLACED: shut down on a displaced substrate without closing the store.
#   4  EXIT_PATH_NOT_REGULAR: a planted pidfile/store path or an unusable maintenance-lock directory; NOT retried.
#   5  EXIT_STORE_BEHIND_SCHEMA: the store is absent, not an ENGRAM store, unreadable, or behind (flag OFF).
#   6  EXIT_STORE_MAINTENANCE: an offline repair (or another holder) holds the maintenance lock.
#   7  EXIT_SETUP_FAILED: flag ON, the owner's own one-time setup failed (backup, a rung, or the setup lock).
# 5, 6 and 7 are retried without bound, with back-off, by the supervisor (they are in no restart-prevent list):
# the causes of 7 include transient ones (a full disk, a busy store), so a bounded retry would turn a passing
# fault into a permanent stop; only 4 is a permanent stop.
# The `engramd` config key (JSON `true` only; default OFF, not in DEFAULT_ON) that makes start() run the
# store's one-time setup on its own connection instead of refusing a store that is behind.
SETUP_VIA_OWNER_FLAG_KEY = "setup_via_owner"

# #3240 item 2: methods that never touch the store and so are exempt from the
# displacement self-check. Every OTHER registered method is guarded by
# default (a new store method that forgets the guard fails safe).
NO_STORE_METHODS = frozenset({"ping"})

# #5297 (S-3a of #2652) and #5438 (S-3b): the tools the owner runs for the server, each a `read` method named exactly
# like the tool. tool -> does it take a `payload_json` string. The wire params are {"payload_json": <the tool's raw
# string argument>} for True and {} for False (the RAW string, not a parsed dict, so the body's own error replies are
# byte-equal on both paths). The tools in EMBEDDING_READ_METHODS also carry a `vectors` block (the owner has no
# embedding model: the caller computes the vectors and lends them). `engram_query` has its method here but the server
# does not route it. `engram_query_pattern` may answer `needs_vectors`, naming the texts to lend on the next call.
# NOT here, and registered nowhere in the owner: engram_sign, engram_cascade_frontier, engram_scan_emergence, engram_embedding_cluster and
# engram_diagnose. engram_scan_emergence and engram_embedding_cluster compute pairwise cosine similarity, which the
# owner's statement deadline cannot stop (scan_emergence: issue 5323; embedding_cluster now uses the one-pass similarity
# matrix and has not joined yet); diagnose is not a pure store read: it starts a `git ls-files`
# subprocess when the data home is a git repository and reads the calling process's HOME and ENGRAM_HOME, so it stays on
# the server (ruling of 2026-12-26, issue 5297).
# This is the owner's own copy of `engram_tool_reads.TOOL_READS` (the owner cannot import that module at start-up: it
# pulls in engram_core and the family modules); a cell pins the two equal.
TOOL_READ_METHODS = {
    "engram_stats": True,
    "engram_list_focused": False,
    "engram_focus_sets": False,
    "engram_list": True,
    "engram_surface": True,
    "engram_query": True,
    "engram_query_pattern": True,
}
# The tools of TOOL_READ_METHODS whose body embeds text: their wire params also carry `vectors` (#5438).
EMBEDDING_READ_METHODS = frozenset({"engram_surface", "engram_query", "engram_query_pattern"})
# #5473 (piece 3a): the owner's own reads, which are not tools: not a key of TOOL_READ_METHODS or of
# `engram_tool_reads.TOOL_READS`, and so not in the tool list. They run through the tool reads' own code
# (`_handle_tool_read`, `_run_tool_read_body`), on the heavy lane, with the same lock, deadline, write refusal, size limit,
# loop refusal and shutdown; they embed nothing and take the lent `vectors` block. Never on the light lane: no row of
# MEASURED_LIGHT, and no index required. `engram_add_observation_read` answers the three facts an observation write needs
# (the author check, the evidence row, the similar observations) in one request.
# `engram_add_lesson_read` answers the similar lessons only (step 6). Each name has its own parameters here and its own
# check in `_internal_read_param_refusal`; the value is what the body is given, in its order.
INTERNAL_READ_ARGS = {
    "engram_add_observation_read": ("claim", "author_id", "evidence"),
    "engram_add_lesson_read": ("claim",),
}
INTERNAL_READ_METHODS = frozenset(INTERNAL_READ_ARGS)
# The similar search of such a read gets a deadline of its own, shorter than the request's, so a slow
# advisory search is never what stops the facts: the search stops at the earlier of this long after it starts and this
# long before the request's own execution deadline. Both numbers are chosen, not measured.
SIMILAR_SEARCH_DEADLINE_S = 1.0
SIMILAR_SEARCH_MARGIN_S = 0.25
LENT_VECTOR_DIM = 384
_VECTOR_BLOCK_KEYS = frozenset({"model", "available", "texts", "data"})
# How long stop() waits for tool bodies still running on the tool-read connections before it parks a connection
# instead of closing it (a body never has its connection closed under it). One budget for both lanes.
TOOL_READ_CLOSE_WAIT_S = 2.0

# -- the two tool-read lanes (#5297, U4) -----------------------------------------------------------------
# `light` answers the calls a measured row covers; every other tool read runs on `heavy`. So a slow tool never holds
# the lock the recall of each prompt waits for.
LIGHT_HOLD_MAX_S = 0.5  # a row covers a call only if its measured hold is at or under this
SURFACE_LOCK_WAIT_S = 0.5  # engram_surface waits for a lane's lock at most this long in all
SLOW_LIGHT_LOG_WINDOW_S = 3600.0  # at most one "held the light lane" line per tool in this time
SLOW_LIGHT_LOG_MAX_TOOLS = 16

# What a row says about ONE field of the payload. `_Fixed`: this value, of this type. `_IntRange`: an integer (not a
# bool) from lo to hi. `_Text`: a string, of at most `max_chars` characters if given. A field a row names must be
# there, unless its `_Text` says `or_absent`.
_Fixed = namedtuple("_Fixed", "value")
_IntRange = namedtuple("_IntRange", "lo hi")
_Text = namedtuple("_Text", "max_chars or_absent", defaults=(None, False))
# `index`: the state of the lane's vector index the row was measured in, "usable" or "missing". The payload limit is
# in bytes of the `payload_json` string the body receives.
_LightRow = namedtuple("_LightRow", "tool index max_payload_bytes fields hold_s store measured_by link")

MEASURED_LIGHT = (
    # `hold_s` is the largest hold seen at 64,000 characters in any run (0.434 s, plain `dev`, second evening). The code
    # first timed gave at most 0.248 s on the first evening and 0.429 s on the second, so no code change explains the
    # difference; its cause is not known. So 0.434 s is not a settled property of the code, and the row is timed again,
    # and once on each seat, before the setting goes on there.
    _LightRow(
        tool="engram_surface",
        index="usable",
        max_payload_bytes=ec.SURFACE_PAYLOAD_MAX_BYTES,
        fields={
            "query": _Text(max_chars=ec.SURFACE_QUERY_MAX_CHARS),
            "top_k": _IntRange(1, 10),
            "semantic": _Fixed(True),
            "embed_query": _Text(or_absent=True),
            "include_query_embedding": _Fixed(True),
        },
        hold_s=0.434,
        store="21,159 nodes, 388,366,336 bytes; 21,186 nodes, 389,193,728 bytes",
        measured_by="Borges, 2026-12-27 and 2026-12-28",
        link="https://github.com/engram-agents/engram/issues/5297#issuecomment-8141272954",
    ),
)


def _rows_for(tool: str) -> list:
    return [row for row in MEASURED_LIGHT if row.tool == tool and row.hold_s <= LIGHT_HOLD_MAX_S]


def _field_covered(spec, present: bool, value) -> bool:
    if not present:
        return isinstance(spec, _Text) and spec.or_absent
    if isinstance(spec, _Fixed):
        return type(value) is type(spec.value) and value == spec.value
    if isinstance(spec, _IntRange):
        return type(value) is int and spec.lo <= value <= spec.hi
    return type(value) is str and (spec.max_chars is None or len(value) <= spec.max_chars)


def _no_key_twice(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("a key is given twice")
    return obj


def _covered_states(tool_reads, tool: str, payload_json) -> frozenset:
    """The index states in which a row covers this call; empty = the call is not covered. The payload is read with
    the body's own parse, and only for a tool that has a row. Anything whose meaning is not certain (not a JSON
    object, a key given twice, a field no row names, a wrong type or value) is not covered. Never refuses and never
    changes the payload: the body gets the raw string."""
    rows = _rows_for(tool)
    if not rows or payload_json is None:
        return frozenset()
    size = len(payload_json.encode("utf-8", "surrogatepass"))
    rows = [row for row in rows if size <= row.max_payload_bytes]
    if not rows:
        return frozenset()
    try:
        json.loads(payload_json, object_pairs_hook=_no_key_twice)
        params, err = tool_reads._parse_payload(payload_json)
    except Exception:  # noqa: BLE001 -- a payload that cannot be read is not covered; the body answers it
        return frozenset()
    if err:
        return frozenset()
    return frozenset(
        row.index for row in rows
        if set(params) <= set(row.fields)
        and all(_field_covered(spec, name in params, params.get(name)) for name, spec in row.fields.items()))


class _ToolReadLane:
    """One tool-read connection of the owner with what belongs to it: its read lender, whether the vector index
    did not load on it, the lock that serialises its use (one body at a time), and the flag the shutdown sets under
    that lock so no request opens a connection nothing would close. Opened lazily, at its first use."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.conn: "sqlite3.Connection | None" = None
        self.lent = None
        self.vec_failed = False  # #5438: the extension did not load on `conn`
        self.lock = threading.Lock()
        self.closed = False

# #3240 item 2: connections of a displaced owner are parked here for the life
# of the process and never closed or cleared. Merely dropping the references
# does NOT avoid a clean close in CPython: an unreferenced sqlite3.Connection
# is closed by GC, and interpreter finalization closes the rest -- and the
# last close of a stale holder checkpoints an orphan WAL over newer data
# (see engram_walguard's docs for the harm). A displaced process is meant to
# EXIT (main() -> os._exit(EXIT_DISPLACED)); calling start() again in the same
# process after a displaced stop is unsupported -- the parked fds make a fresh
# store at the same path read as displaced. Restart the process instead.
_DISPLACED_CONNECTIONS_KEEPALIVE: list = []
DEFAULT_STORE_NAME = "knowledge.db"

# Response-size cap for INCOMING requests TO the owner (contract item 10).
# Deliberately smaller than engramd_client.MAX_RESPONSE_BYTES (10 MiB --
# the CLIENT's own cap on the OWNER's *response*, sized for query results):
# incoming REQUESTS are small control-plane JSON (a method name, a handful
# of params, a request_id), never bulk data, so 1 MiB is already generous
# headroom for a well-formed caller while still bounding a runaway/hostile
# peer. See the fairy handoff's design-choices section for this reasoning
# stated plainly, since the fairy spec left the exact number to the
# builder's judgment.
#
# #3707 round 3: the value now lives in engramd_client (the client checks it
# before connecting, so it is the single source); this is an alias.
MAX_REQUEST_BYTES = ec.MAX_REQUEST_BYTES

# Production default for the per-request end-to-end deadline (contract item
# 8), measured from ACCEPT. Generous enough for a legitimately slow
# operation (e.g. a large snapshot()) while still bounding a hung or
# trickling client; test fixtures use a much shorter value
# (tests/test_engramd_owner.py: REQUEST_DEADLINE) so the suite runs fast.
DEFAULT_REQUEST_DEADLINE = 5.0  # seconds

# Production default for snapshot()'s OWN, larger, named request-deadline
# budget (#3194 round 2, Borges's ruling: "5s is not a realistic backup
# budget for a real knowledge.db. It must still be a named, finite number.
# 'No budget for internal operations' is not an allowed value."). Still
# anchored to the SAME accept-time deadline as every other method -- see
# the module docstring's "Per-request deadline, round 2" section and
# _handle_connection() below. The dispatching agent measured a real 48.62
# MB knowledge.db backing up via this exact call path in 0.0758s on this
# fleet's hardware, so 30s is generous headroom, not a tight fit.
SNAPSHOT_REQUEST_DEADLINE = 30.0  # seconds

# The stepping granularity for snapshot()'s deadline-checked backup (#3194
# round 2). Passed as sqlite3.Connection.backup()'s own `pages=` argument:
# the `progress` callback fires once per this many pages copied, and is
# where the deadline is actually checked/enforced -- see _handle_snapshot()
# below. 100 pages (SQLite's default page size is 4096 bytes, so ~400 KiB
# per step) balances two things: fine enough granularity that "one step" of
# overrun (Borges's #3194 amended-contract ruling, point 3's allowance --
# NOT one of the original issue #3096 numbered contract items, a
# reviewer-fairy-caught miscitation this comment used to carry) stays
# small even for a large store,
# while not so fine (e.g. pages=1) that Python-level callback overhead
# meaningfully slows down a normal, well-inside-budget backup.
SNAPSHOT_BACKUP_STEP_PAGES = 100

# The MAXIMUM wall-clock time a single backup step (SNAPSHOT_BACKUP_STEP_PAGES
# pages) may take, and therefore the deadline-overrun allowance the design
# doc's "budget plus one step" language (§4, ruling on #3194's comment
# thread) actually names -- Mira's security review of the paired doc PR
# (#3200) found the original round-2 text left this allowance unbounded
# ("permits 'deadline plus one step' without stating/bounding that step");
# Borges's fold requires the implementation to name its stop step AND state
# its maximum wall time, with that stated figure as the allowance, no
# number invented. MEASURED, not picked: on this seat, backing up an ~78 MB
# store (the same shape tests/test_engramd_owner.py's _seed_large_store()
# uses) with pages=SNAPSHOT_BACKUP_STEP_PAGES, the slowest of 201 steps was
# 0.0248s (the first step, plausibly warm-up cost; the remaining 200 steps
# were all under 0.0016s). This constant is that measurement with a 4x
# safety margin for a slower/loaded machine, not a tighter fit -- a test
# that asserts completion by (deadline + this constant) is the
# measured/bounded allowance the doc now requires, not an invented one.
SNAPSHOT_BACKUP_STEP_MAX_WALL_TIME = 0.1  # seconds

# Bounds the number of CONCURRENT finalize operations (fsync + os.replace)
# this owner will run at once (#3194 round 5, Borges's revised ruling,
# point 3: "2 is a reasonable start"). A STARTING HYPOTHESIS, not a
# measured ceiling -- unlike SNAPSHOT_BACKUP_STEP_MAX_WALL_TIME above, no
# measurement informs this number; it exists so an unbounded pile of
# slow-disk finalize threads and their temp files can never accumulate. A
# snapshot() call that finds no free slot is refused `rejected/busy`
# immediately, before any work (the store lock, the backup, the temp
# file) begins -- see `_handle_snapshot()`'s own docstring for the full
# protocol.
SNAPSHOT_FINALIZE_SLOTS = 2

# The part of snapshot()'s request deadline held back for DELIVERING the
# response (#3194 round 6, Borges's ruling on the round-5 send-gate
# finding). The design's one deadline covers frame acquisition, execution
# AND response delivery, so execution must stop earlier:
#   execution_deadline = request_deadline - SNAPSHOT_RESPONSE_RESERVE
# and everything execution-side (the backup progress check, the request
# thread's wait on the finalize worker, the worker's abandon-or-commit
# gate) uses it. A timeout-driven response is then composed with this
# reserve still in hand, and the send gate in _handle_connection() (which
# still compares against the REQUEST deadline, and stays) lets it through.
# Read at CALL time, so tests can monkeypatch it.
#
# MEASURED, not picked: time from the execution deadline to the end of
# compose + json.dumps + sendall (+ close) of the largest response the
# owner can produce on a timeout (the 344-byte commit: "indeterminate"
# shape), on a real EngramdOwner and a real unix-socket client, 1,000
# iterations each. Python 3.12.3, Linux 6.6.87.2-microsoft-standard-WSL2
# x86_64, 32 CPUs. Idle: min 0.10 ms / median 0.16 ms / p99 0.60 ms / MAX
# 3.0 ms. Under 4 busy-loop processes: median 0.13 ms / p99 0.31 ms / MAX
# 0.42 ms. 0.25 s is ~80x the worst observed (3.0 ms) -- chosen for scheduler
# stalls (a paused/loaded CI runner or a stop-the-world GC), not to fit the
# steady state. That ~80x is the margin for the worker/committing shape,
# which is composed right at the execution deadline. The MID-BACKUP abort
# shape is composed up to one backup step later (SNAPSHOT_BACKUP_STEP_MAX_
# WALL_TIME, 0.1 s) plus close/unlink, so the inequality that actually has
# to hold is reserve >= step allowance + delivery (0.25 >= 0.1 + ~0.004,
# about 2.4x the allowance); it is exercised over a real socket by
# test_r6_mid_backup_abort_reaches_real_client_*. The margin is a judgment about stalls, not a measurement of
# them; the result is still not a guarantee, which is why a client must read
# an Unavailable from snapshot() as INDETERMINATE (see _handle_snapshot()).
# To re-measure: wrap `_handle_connection()`, note accept time, and record
# (return time) - (accept + snapshot_request_deadline - reserve) for a real
# snapshot() call over the socket with a slow os.replace injected so the
# commit state straddles the execution deadline (temporarily set the reserve
# small enough that the send gate does not drop the response); 1,000+
# iterations, idle and loaded, and report the MAX.
SNAPSHOT_RESPONSE_RESERVE = 0.25  # seconds

# The part of `read`'s request deadline held back for DELIVERING its response
# (U4d, #3197) -- the same reason as SNAPSHOT_RESPONSE_RESERVE above: the send
# gate in _handle_connection() drops a response composed after the REQUEST
# deadline, so a read that overruns must stop SOONER or its own
# `deadline_exceeded` rejection never reaches the client (it would read as
# Unavailable). Same value, deliberately NOT re-measured for `read`: the
# rejection it must deliver is a ~200-byte wire dict, smaller than the snapshot
# timeout shapes the 0.25 s was measured against (80x margin there), and the
# abort point is one progress-handler tick (PROGRESS_HANDLER_INSTRUCTION_COUNT
# VM instructions, microseconds), not a backup step. Read at CALL time so a
# test can monkeypatch it.
READ_RESPONSE_RESERVE = 0.25  # seconds

# #3665: the typed `df` method (design seat ruling, crossing 9958). DF_TERMS_MAX
# bounds one request: 1000 is the IDF hook's real batch size
# (engram_idf.IDF_BATCH_TERMS on U6b, where a cell pins the equality), so a
# full hook batch is exactly one request. DF_TERM_MAX_BYTES caps one term in
# UTF-8 BYTES. Measured 2026-10-12: the longest term in a real vocab
# (~/.engram/knowledge.db under $ENGRAM_HOME, nodes_fts_vocab, 15536 terms) is 64 bytes (a sha256
# hex token); engram_idf.tokenize (`[a-z]{2,}[a-z0-9_]*`) has NO upper bound on
# token length, so the cap is a chosen bound: next power of two >= 2x the
# measured max is 128, floored at 256.
# DF_SQL is the ONE fixed statement `df` executes -- byte-identical to
# engram_idf.IDF_BATCH_SQL, with the terms bound as a single JSON-list
# parameter; no client text ever becomes SQL. DF_VOCAB_DDL_SQL reads the vocab
# table's DDL so only the `row` fts5vocab variant is served. Both run on
# `_client_read_conn` under its authorizer floor.
DF_TERMS_MAX = 1000
DF_TERM_MAX_BYTES = 256
DF_SQL = "SELECT term, doc FROM nodes_fts_vocab WHERE term IN (SELECT value FROM json_each(?))"
DF_VOCAB_DDL_SQL = "SELECT sql FROM sqlite_master WHERE name = 'nodes_fts_vocab'"
# fts5vocab(<table>, <type>) with the identifier / type optionally quoted any of
# the ways SQLite accepts; the type is captured and compared case-insensitively.
_DF_VOCAB_VARIANT_RE = re.compile(
    r"""USING\s+fts5vocab\s*\(\s*(?:"[^"]*"|'[^']*'|\[[^\]]*\]|`[^`]*`|[\w$]+)\s*,\s*["'\[`]?\s*(\w+)\s*["'\]`]?\s*\)""",
    re.IGNORECASE,
)
# SQL comments are removed from the stored DDL before the pattern above runs, so
# a commented-out `USING fts5vocab(..., row)` cannot be read as the module clause.
# A comment marker inside a quoted identifier would truncate the DDL, which can
# only fail CLOSED (no match -> unsupported_vocab_variant), never open.
_DF_SQL_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)|--[^\n]*", re.DOTALL)
# The ONLY statements `_ClientReadGate.execute_typed` will prepare (#3665 F2).
_TYPED_STATEMENTS = frozenset({DF_SQL, DF_VOCAB_DDL_SQL})

# Owner-side bound on a client `read` RESULT, as serialised on the wire (U4d
# round 2, S3). The client refuses any response over ec.MAX_RESPONSE_BYTES
# (10 MiB) and reads that as Unavailable -- which tells the agent to restart a
# healthy owner for what is a deterministic, never-going-to-succeed oversize.
# So the owner refuses first, as `Rejected(result_too_large)`: 8 MiB, a fixed
# 2 MiB below the client's cap, far more than the envelope (`{"status": "ok",
# "result": ...}` + request_id + framing newline, a few hundred bytes) can add.
# It is measured row by row on the exact JSON the send path emits (json.dumps
# defaults), so the check also stops the work: at most this bound plus one row
# is ever serialised, which keeps serialisation inside the request deadline
# for any result the owner will actually send.
MAX_READ_RESPONSE_BYTES = 8 * 1024 * 1024

# #3740 Cut A: the typed `chain` method (design seat ruling, issue comment
# 6133024506). It runs `engram_core.generalization_chain` ITSELF on the
# client-read connection (no second implementation of the walk) and returns its
# dict. CHAIN_NODE_ID_MAX_BYTES caps the start id in UTF-8 BYTES: real node ids
# are a short prefix and a counter (a dozen bytes or so), and 256 is the same chosen
# ceiling as DF_TERM_MAX_BYTES. CHAIN_MAX_DEPTH_CAP is the CLAMP ceiling for
# `max_depth` and equals the default of generalization_chain's signature (a cell
# pins the equality through `inspect`): the hook never asks for more, and a
# larger request is served at the cap, not refused. CHAIN_RESULT_MAX_BYTES is the
# bound `read` applies to its serialised reply, reused rather than invented
# twice: `claim` is unbounded by design, so an oversized chain is refused by
# NAME (`chain_result_too_large`), never truncated. Read at CALL time, so a test
# can monkeypatch it. The cap is enforced AFTER the reply is built: peak memory for one
# request is bounded by the store's size (the walk reads `claim` unbounded), not by this cap.
CHAIN_NODE_ID_MAX_BYTES = 256
CHAIN_MAX_DEPTH_CAP = 4
CHAIN_RESULT_MAX_BYTES = MAX_READ_RESPONSE_BYTES

# #3741: the typed `confidence_by_type` method. At most this many modes per request (the
# four window modes of engram_stats); a longer list is REFUSED by name, never clamped
# (docs/internal/2652-security-slice-design.md section 3.6, typed-op input bounds).
CBT_MAX_MODES = 4
# The mode names (equal to engram_stats.STATS_MODES; a cell pins the equality). Held here so
# validation, which runs before any runtime import, needs no import.
CBT_MODES = ("all", "1-turn", "7-turn", "30-turn")

# The longest the accept loop waits before it looks at the shutdown flag again (also the listening
# socket's own timeout). stop() wakes the loop through a socket pair (#5579), so this is only the
# fallback for a wake-up byte that could not be sent.
ACCEPT_POLL_INTERVAL = 0.2  # seconds

# How long stop() waits, after the cleanup, for busy handlers to finish (#5579). A handler sends its
# reply after it has let go of the store, and the process may end as soon as stop() returns; this
# covers building and sending the reply. A longer write is already covered by the cleanup's wait for
# `_owner_lock`. A handler that never ends (a silent client) delays stop() by this much, not more.
STOP_ANSWER_GRACE_S = 0.2
STOP_ANSWER_POLL_S = 0.005
# While accept() keeps failing, at most one log line this often (#5579).
ACCEPT_ERROR_LOG_INTERVAL_S = 60.0

# Connection handler threads (#3678, U7). Starting a fresh thread for every accepted
# connection cost ~0.066 ms of each owner round trip (the U7 stage profile). A finished
# handler now waits for the next connection instead of exiting; the accept loop hands a
# connection to an IDLE handler when one exists and starts a new one only when none is
# idle. Capacity is never below spawn-per-connection: a connection is never queued
# behind a busy handler, so clients that hold their connections (until the request
# deadline drops them) cannot starve a fresh client of a handler. Idle handlers beyond
# IDLE_WORKER_CAP exit after IDLE_WORKER_TIMEOUT seconds idle, so a burst leaves at most
# the cap behind; stop() releases every idle handler.
WORKER_THREAD_PREFIX = "engramd-worker"
IDLE_WORKER_CAP = 4
IDLE_WORKER_TIMEOUT = 60.0  # seconds

# Peer-credential refusals (#3845). After the typed rejection the owner does
# shutdown(SHUT_WR) and DRAINS the refused peer's request (never parsing it) before
# closing: closing with unread bytes in the receive queue makes a client that reads to
# EOF get ConnectionResetError after the (delivered) rejection. The drain is bounded by
# min(REFUSAL_DRAIN_BUDGET, the remaining request deadline) and by max_request_bytes.
# A refused peer that sends nothing is therefore held up to this budget instead of
# being closed at once. Each refusal logs one WARNING, rate-limited per peer uid with a
# lazy window (no timer): PEER_REFUSAL_LOG_WINDOW seconds, at most
# PEER_REFUSAL_LOG_MAX_UIDS uids tracked (oldest evicted). At most MAX_REFUSAL_DRAINS
# drains run at once, GLOBAL across peers, so a flood of silent foreign connections
# cannot cost one held handler thread each. A refusal that finds no free slot sends the
# rejection and closes at once -- no shutdown, no drain, no hold -- so only an
# overflowing read-to-EOF send-first client loses the clean EOF (it gets
# ConnectionResetError after the delivered rejection). The log line is written either way.
REFUSAL_DRAIN_BUDGET = 0.5  # seconds
MAX_REFUSAL_DRAINS = 8
PEER_REFUSAL_LOG_WINDOW = 60  # seconds
PEER_REFUSAL_LOG_MAX_UIDS = 64

# Failed requests (#4271). Every request that does not end in a delivered, non-rejected reply logs ONE
# WARNING (route, cause, elapsed): before this a client-side "reason: timeout" left the owner log with
# nothing to say. Rate-limited per (route, cause) by the SAME limiter the peer refusals use: a lazy
# window of REQUEST_FAILURE_LOG_WINDOW seconds, at most REQUEST_FAILURE_LOG_MAX_KEYS keys (oldest evicted).
# The closed cause set: request_unread, malformed_request, deadline_before_send, send_failed:<OSError class>,
# rejected:<sanitized reason>, handler_error:<exception class> (an exception raised outside _dispatch and
# not yet logged; logged at ERROR with its traceback, not WARNING). A request whose method raised
# unexpectedly logs its one ERROR instead (same limiter). The ONE sanctioned case of two records for one
# request: an exception escaping AFTER the request already has a record logs a second, labelled ERROR,
# `secondary exception after this request's failure record` (key (route, "secondary:<Class>")).
REQUEST_FAILURE_LOG_WINDOW = 60  # seconds
REQUEST_FAILURE_LOG_MAX_KEYS = 64
_REQUEST_FAILURE_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")
_REQUEST_FAILURE_TEXT_LIMIT = 40


def _request_failure_text(value) -> str:
    """Each control character -> one space, then cut to 40 characters. Used for the route and for a
    rejection's reason, both of which a client can influence."""
    return _REQUEST_FAILURE_CONTROL_RE.sub(" ", str(value))[:_REQUEST_FAILURE_TEXT_LIMIT]


class _KeyedRateLimiter:
    """The ONE lazy-window limiter behind the owner's bounded WARNINGs (#3845 peer refusals, #4271
    failed requests): per key, the first event of a window is admitted, later ones inside the window are
    counted, and the first admitted event after the window learns the count it missed. No timer, so a burst
    followed by silence never prints its count. At most `max_keys` keys are tracked, oldest window
    evicted. `table` maps key -> [window_start, suppressed]."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.table: dict = {}

    def admit(self, key, now: float, window: float, max_keys: int):
        """None = suppressed (counted). Else the number suppressed in the previous window (0 if none)."""
        with self._lock:
            entry = self.table.get(key)
            if entry is not None and now - entry[0] < window:
                entry[1] += 1
                return None
            carried = entry[1] if entry is not None else 0
            self.table.pop(key, None)  # re-insert last: order = window start
            while len(self.table) >= max_keys:
                del self.table[next(iter(self.table))]
            self.table[key] = [now, 0]
            return carried


# Time split on the failed and slow request lines (#4271). A failed request's line, and ONE WARNING for a
# delivered request over SLOW_REQUEST_LOG_MS, say where the time went: the phases of the request and the
# worker thread's own CPU, disk blocks and context switches. Without it a cold disk read and a busy Python
# thread look the same. Output goes to the owner log only; nothing is added to any reply.
SLOW_REQUEST_LOG_MS = 500


def _split_clock() -> float:
    """The split's own clock read. Looked up at CALL time so a test can make only the split's reads raise
    and so a patched `time` module still drives it."""
    return time.monotonic()


def _split_usage() -> tuple:
    """(cpu seconds, blocks read, voluntary switches, involuntary switches) of the calling thread, from ONE
    getrusage(RUSAGE_THREAD) read. Without RUSAGE_THREAD (macOS): CPU from time.thread_time and None for the
    rest, which print as n/a. Everything is looked up at call time."""
    flag = getattr(resource, "RUSAGE_THREAD", None) if resource is not None else None
    if flag is not None:
        r = resource.getrusage(flag)
        return (r.ru_utime + r.ru_stime, r.ru_inblock, r.ru_nvcsw, r.ru_nivcsw)
    return (time.thread_time(), None, None, None)


class _RequestMarks:
    """The phase marks of ONE request, held in a threading.local on the owner (workers are reused, so the
    owner sets it at the top of `_handle_connection` and clears it in the `finally`). Shared code only
    (`_handle_connection`, `_run_client_read`, `_owner_write`); no handler marks anything. Every method
    swallows its own failure and flags `broken`, so a failing instrument can change nothing on the wire."""

    __slots__ = ("accept", "dispatch_start", "dispatch_end", "first_lock_begin", "lock_wait", "run", "runs",
                 "depth", "run_start", "usage0", "broken")

    def __init__(self, accept: float) -> None:
        self.accept = accept
        self.dispatch_start = self.dispatch_end = self.first_lock_begin = self.run_start = None
        self.lock_wait = 0.0  # seconds, summed over the outermost lock sections
        self.run = 0.0
        self.runs = 0  # sections that were acquired and released: 0 means run is n/a, not 0
        self.depth = 0
        self.broken = False
        try:
            self.usage0 = _split_usage()
        except Exception:
            self.usage0 = None

    def dispatch_begin(self) -> None:
        try:
            self.dispatch_start = _split_clock()
        except Exception:
            self.broken = True

    def dispatch_done(self) -> None:
        try:
            self.dispatch_end = _split_clock()
        except Exception:
            self.broken = True

    def lock_section(self, ok: bool, begin: float, end: float) -> None:
        """An acquire that began at `begin` and returned at `end` (acquired when `ok`). Only the outermost
        section counts: a nested one is inside the outer one's run."""
        try:
            if self.depth == 0:
                if self.first_lock_begin is None:
                    self.first_lock_begin = begin
                self.lock_wait += end - begin
                if ok:
                    self.run_start = end
                    self.depth = 1
            elif ok:
                self.depth += 1
        except Exception:
            self.broken = True

    def lock_section_now(self, ok: bool, begin: float) -> None:
        try:
            self.lock_section(ok, begin, _split_clock())
        except Exception:
            self.broken = True

    def lock_released(self) -> None:
        """Call just before the release of a lock whose acquire succeeded."""
        try:
            self.depth -= 1
            if self.depth == 0:
                self.run += _split_clock() - self.run_start
                self.runs += 1
        except Exception:
            self.broken = True


def _split_ms(seconds: float) -> int:
    return int(round(seconds * 1000))


def _split_columns(marks: "_RequestMarks | None", now: float) -> str:
    """The columns, closed at the SAME `now` the record uses for `elapsed`, so the printed numbers add up to
    it (within rounding). `after_lock` is the remainder of `_dispatch`, which makes the sum hold by
    construction. n/a means not measured or not reached, never 0. Raises when there is nothing to print."""
    if marks is None or marks.broken:
        raise ValueError("no usable marks")
    read = _split_ms((now if marks.dispatch_start is None else marks.dispatch_start) - marks.accept)
    if marks.dispatch_start is None:  # failed before _dispatch: read holds everything
        return f"; split ms: read {read}, dispatch n/a, lock_wait n/a, run n/a, send n/a"
    if marks.dispatch_end is None:
        raise ValueError("dispatch never ended")
    send = _split_ms(now - marks.dispatch_end)
    dispatch = marks.dispatch_end - marks.dispatch_start
    if marks.first_lock_begin is None:  # a handler with its own lock code, or no lock reached
        return f"; split ms: read {read}, dispatch {_split_ms(dispatch)}, lock_wait n/a, run n/a, send {send}"
    before = marks.first_lock_begin - marks.dispatch_start
    after = dispatch - before - marks.lock_wait - marks.run
    run = _split_ms(marks.run) if marks.runs else "n/a"
    return (f"; split ms: read {read}, before_lock {_split_ms(before)}, lock_wait {_split_ms(marks.lock_wait)}, "
            f"run {run}, after_lock {_split_ms(after)}, send {send}")


def _split_thread(marks: "_RequestMarks | None") -> str:
    """The thread figures: deltas between the request's first usage read and one read now."""
    if marks is None or marks.usage0 is None:
        raise ValueError("no usage at the start")
    start, end = marks.usage0, _split_usage()
    cpu = _split_ms(end[0] - start[0])
    if start[1] is None or end[1] is None:
        return f"; thread: cpu {cpu} ms, blocks n/a, switches n/a"
    return (f"; thread: cpu {cpu} ms, blocks {end[1] - start[1]}, "
            f"switches {end[2] - start[2]} voluntary {end[3] - start[3]} involuntary")


def _split_text(marks: "_RequestMarks | None", now: float) -> str:
    """The split for one record; never raises. A part that could not be had prints `; split n/a` in its
    place, so a failing instrument costs the line its numbers and nothing else."""
    if marks is None:
        return "; split n/a"
    try:
        columns = _split_columns(marks, now)
    except Exception:
        columns = "; split n/a"
    try:
        thread = _split_thread(marks)
    except Exception:
        thread = "; split n/a"
    return columns + thread

# Accept backlog (#3680). listen(5) let a burst of ~6+ simultaneous hook processes
# overflow the kernel's accept queue: the client's connect() failed at once with EAGAIN
# although the owner was healthy. The kernel caps this at net.core.somaxconn (Linux) /
# the platform limit, so SOMAXCONN is "as large as the platform allows", not a number
# picked by hand. It is NOT the concurrency control (there is none, by design: see
# above); it only absorbs a burst of clients starting together.
OWNER_LISTEN_BACKLOG = socket.SOMAXCONN

# Mode applied to both the socket's `run/` parent directory and the socket
# file itself (#3194, design doc §2.1 + Borges's issue-#3194 ruling). The
# directory is the PRIMARY gate (created 0700 before bind, ACLs stripped);
# the socket's own mode is defense-in-depth, set explicitly rather than
# left to whatever the process umask produces (measured: a plain bind()
# leaves the socket at 0755 -- design doc §2.1/P5).
RUN_DIR_MODE = 0o700
SOCKET_FILE_MODE = 0o700

# Linux ucred{pid, uid, gid} -- SO_PEERCRED's wire shape (design doc §2.2).
# Native alignment ("@") and an explicit expected byte length are BOTH
# load-bearing: a parser written with "=" (standard sizes, no alignment)
# reads the buffer as the wrong shape on some platforms, and pinning the
# length to whatever calcsize() returns would silently agree with that
# mistake instead of catching it. struct.unpack_from() (never a slice) is
# what makes a short/malformed buffer RAISE instead of silently decoding
# to uid 0 -- see _check_peer_credentials() and contract test 2's
# discrimination mutation (slice form int.from_bytes(raw[4:8], "little")).
PEERCRED_STRUCT_FORMAT = "@3i"
PEERCRED_STRUCT_SIZE = struct.calcsize(PEERCRED_STRUCT_FORMAT)  # 12 on this fleet's Linux seats

# ---------------------------------------------------------------------------
# Darwin arm (#3666, design doc §2.1, §2.2, §2.5). Everything below is used
# only when `_owner_arm() == "darwin"` (#3708: `platform.system()` is the one
# discriminator at every site); the Linux arm above is unchanged.
# ---------------------------------------------------------------------------

# Darwin xucred{cr_version, cr_uid, cr_ngroups, cr_groups[16]} -- LOCAL_PEERCRED's
# wire shape. NATIVE alignment ("@") and a literal 76 are both load-bearing:
# calcsize("@IIh16I") is 76, calcsize("=IIh16I") is 74, and a length pinned to
# calcsize() would agree with the wrong ("=") format (design doc §2.2).
DARWIN_PEERCRED_STRUCT_FORMAT = "@IIh16I"
DARWIN_PEERCRED_STRUCT_SIZE = 76
# cr_version of the xucred layout this parser understands (XUCRED_VERSION).
DARWIN_XUCRED_VERSION = 0
# getsockopt() level for AF_LOCAL options. Python exports neither SOL_LOCAL nor
# LOCAL_PEERPID, so this is a literal (measured: design doc P2). It is NOT
# SOL_SOCKET: LOCAL_PEERCRED at SOL_SOCKET succeeds and returns 4 zero bytes.
SOL_LOCAL = 0

# The Darwin socket-path limit (103 usable bytes, measured) lives with the
# shared #3696 contract: engramd_client.DARWIN_SOCKET_PATH_MAX_BYTES.

# Prerequisites of the Darwin permission layer, as named module constants so a
# test can point one at a missing path and exercise the real existence check.
# `chmod` is called by ABSOLUTE path, never found through PATH: a gnubin-first
# PATH would resolve to GNU chmod (which may lack -N). `/dev/fd/<n>` is how the
# strip and the read-back address the already-open run/ fd.
DARWIN_CHMOD = "/bin/chmod"
DARWIN_DEV_FD = "/dev/fd"

# Folders macOS TCC guards by default for an unprivileged process, relative to
# the user's home. THIS IS A DOCUMENTED HEURISTIC PREFIX LIST, NOT A TCC QUERY:
# asking TCC (or probing the folder) would itself raise a consent dialog nobody
# can answer on a launchd-run owner. The list is the three folders; it does not
# follow symlinks (resolving one would touch the protected folder) and is not
# claimed complete.
DARWIN_TCC_PROTECTED_HOME_FOLDERS = ("Documents", "Desktop", "Downloads")


class OwnerAlreadyRunning(RuntimeError):
    """Raised by EngramdOwner.start() when a confirmably-live owner already
    holds this seat's socket (contract item 1). `main()` below catches this
    and exits non-zero with a clear message; callers that embed
    EngramdOwner directly (e.g. tests) see the exception itself.

    Also raised (#3194, #3152 item 3) when start()'s pre-bind liveness
    check passed but a concurrent process won the actual bind() race --
    the loser reports the same handled exception a pre-check refusal
    would, rather than letting a raw OSError propagate. See
    `_bind_socket_or_raise()` below."""


class OwnerRestartRefused(RuntimeError):
    """Raised by EngramdOwner.start() on an object whose start() has already run (#4068): one object, one
    lifetime, whether that start finished, was stopped, or raised partway. A CALLER error (a programming
    mistake), deliberately NOT in `_REFUSAL_EXIT`: it is not an operator-facing environment condition,
    main() never restarts an owner, and an exit code for it would hand an operator a condition they
    cannot fix. Raised before anything is touched (no lock, connection, socket or pidfile). To start
    again, build a new EngramdOwner."""


class OwnerPermissionUnsupported(RuntimeError):
    """Raised by EngramdOwner.start() when this seat's platform/tooling
    cannot support the socket permission layer (#3194, design doc §2.2's
    posture: "the fallback on an unrecognised platform is to REFUSE TO
    START -- never to skip the check", extended here to the ACL-strip
    requirement of §2.1 and to a missing socket.SO_PEERCRED). A permission
    check that silently no-ops where it cannot run is worse than none --
    the deployment would believe it has one. This build implements the
    Linux arm (#3194) and the Darwin arm (#3666: LOCAL_PEERCRED, `/bin/chmod
    -N` on the run/ fd). A seat on any other platform, or one missing an
    arm's prerequisite (Linux: `os.getxattr` / `os.removexattr` -- #4929: the
    strip and its read-back are xattr calls, no `setfacl`/`getfacl` -- or
    SO_PEERCRED; Darwin: LOCAL_PEERCRED, `/bin/chmod`, `/dev/fd`), refuses to
    start via this exception rather than starting with a silently-unenforced
    permission layer. So does a strip that fails (Linux: an `os.removexattr`
    error other than ENODATA/ENOTSUP; Darwin: a `chmod -N` that exits
    non-zero or does not finish within its timeout); what the READ-BACK finds
    is OwnerAclNotStripped."""


class OwnerStalePathUnsafe(RuntimeError):
    """Raised by EngramdOwner.start() when something other than a plain,
    ownerless socket file sits at the socket path (#3194, design doc
    §2.4: stale-socket replacement must never be a file-overwrite
    primitive). Two cases: a symlink (which could point anywhere -- an
    attacker or a stale reference could make unlink-then-bind write
    through it to an arbitrary location), or a regular file/other
    non-socket object (unknown provenance -- overwriting it sight-unseen
    is exactly the "write a file anywhere the owner can reach" risk the
    design doc names). A distinct exception from OwnerAlreadyRunning
    because the underlying condition is different: this is not "a live
    owner is already here", it's "something unsafe to touch is here"."""


class OwnerPidfileNotRegular(RuntimeError):
    """Raised by EngramdOwner.start() when the pidfile path
    (<ENGRAM_HOME>/engramd.pid) exists and is not a regular file (#3768): a
    FIFO (a write-open would wait for a reader forever), a symlink (a write
    would follow it and truncate its target), a directory, or anything else.
    Raised before the socket is bound when the path is already wrong, and
    after cleaning up the socket and store connections when it turns wrong
    between that check and the write. A distinct exception, with its own exit
    code (EXIT_PATH_NOT_REGULAR), because the owner cannot fall back to
    running without a pidfile: the pidfile carries its liveness, and an owner
    without one reads as down while it holds the socket."""


class OwnerPidfileNotWritable(RuntimeError):
    """Raised by EngramdOwner.start() (and `--preflight`) when the pidfile
    path (<ENGRAM_HOME>/engramd.pid) holds a regular file this user cannot
    write, or holds nothing and its directory is not writable (#4068):
    typically a pidfile left behind by another user, or one whose mode was
    changed. Exit EXIT_PATH_NOT_REGULAR (4), not retried, for
    the same reason as OwnerPidfileNotRegular: retrying cannot fix it, and an
    uncaught PermissionError here was a traceback and a respawn every
    throttle interval (#3709). The text names the path and the remedy."""


class OwnerSocketPathTooLong(RuntimeError):
    """Raised by EngramdOwner.start() when the socket path
    (<ENGRAM_HOME>/run/engramd.sock) is longer in BYTES than an AF_UNIX
    address allows (#3696; the Darwin limit since #3666 -- both are
    `engramd_client.SOCKET_PATH_MAX_BYTES`). Raised before any filesystem
    mutation, so neither engram_home nor run/ is created. The message is
    `engramd_client.socket_path_too_long_reason()`'s text, shared with the
    client's Unavailable detail."""


class OwnerHomeTccProtected(RuntimeError):
    """Raised by EngramdOwner.start() on Darwin when $ENGRAM_HOME sits under a
    folder macOS TCC guards by default (#3666, design doc §2.5). A launchd-run
    owner there would block on a consent dialog nobody can answer, so it
    refuses instead. A heuristic prefix list, not a TCC query -- see
    DARWIN_TCC_PROTECTED_HOME_FOLDERS."""


class OwnerPeerCredentialsMalformed(RuntimeError):
    """Raised by the Darwin peer check when the kernel's LOCAL_PEERCRED answer is
    not the xucred this parser understands (length other than exactly 76, or
    cr_version other than 0). Fail closed: the worker drops the connection and
    the client reads it as Unavailable. A SHORT buffer does not reach this
    class: `struct.unpack_from` raises `struct.error` first, as on Linux."""


class OwnerAclNotStripped(RuntimeError):
    """Raised by EngramdOwner.start() when the run/ directory's ACL, read back
    through the same fd the xattr strip used (`os.getxattr` on
    `system.posix_acl_access` and `system.posix_acl_default`, #4929), still
    carries an entry beyond the base user::/group::/other:: triple (a named
    user or group, a mask::, any default: entry) -- or when that read-back
    itself cannot be completed (an `os.getxattr` error other than
    ENODATA/ENOTSUP, or an xattr blob that does not decode), because an
    unverifiable strip is the silent-gap shape (#3698, design doc §2.2).
    Darwin (#3666) raises it for the same three outcomes of its own read-back
    (`acl_get_fd_np` through the strip's fd): any entry left after `chmod -N`,
    a read-back that cannot complete, and a mode other than 0700.
    Raised before the stale-socket check and the bind, so no socket exists.
    `home/` and `run/` are left behind, owned by this uid, set to mode 0700
    (unless the Darwin mode check is what refused) and carrying whatever
    ACL the strip failed to remove; the next
    start() re-hardens `run/` on every start, so nothing needs cleaning up."""


class OwnerPythonTooOld(RuntimeError):
    """Raised by EngramdOwner.start() when the running Python's sqlite3
    lacks `Connection.setlimit` / `SQLITE_LIMIT_LENGTH` (#3349). The owner
    bounds client-read result size with them; without them it must refuse
    to start with this named reason, never run an unbounded read
    connection."""


class OwnerStoreBehindSchema(RuntimeError):
    """Raised by EngramdOwner.start() when the store is behind the schema this
    code expects (#3753): knowledge.db does not exist, cannot be read as a
    SQLite file, or its `PRAGMA user_version` is below
    `engram_core.LATEST_SCHEMA_VERSION`. (A store path that is not a regular
    file is a different refusal, OwnerStorePathNotRegular.) Started anyway, the owner would
    classify its read templates against the old schema, drop every one that
    needs a newer table, and keep them dropped for its whole lifetime. The
    message names the version found and the version required (or, when the
    version cannot be read, whether the store is locked/busy, corrupt, or the
    check's own import failed). Raised before anything is opened read-write
    and before run/ exists, so a refusal creates no knowledge.db and no run/.
    One qualification: a WAL-mode store (the real one) may gain
    `knowledge.db-wal` / `knowledge.db-shm` sidecar files, because SQLite
    creates them for any connection to a WAL database, `mode=ro` included
    (measured: -wal 0 bytes, -shm a 32 KiB wal-index, the database file
    unchanged)."""


class OwnerStoreMaintenance(RuntimeError):
    """Raised by EngramdOwner.start() when the store-maintenance lock (#3882) is held by something other
    than an owner (an offline repair tool; or its holder file is unreadable), or (round 3) when taking the
    lock hit a retryable resource errno (engram_core.STORE_MAINT_RETRYABLE_ERRNOS; the message names it).
    Raised before the store is probed, so nothing is created, bound or written. main() maps it to EXIT_STORE_MAINTENANCE (6), which
    the supervisor retries with back-off. A distinct class from OwnerAlreadyRunning (another OWNER holds
    the store) and from OwnerStoreLockDirUnusable (the lock directory itself cannot be used)."""


class OwnerSetupFailed(RuntimeError):
    """Raised by EngramdOwner.start() with `engramd.setup_via_owner` ON when the one-time setup the owner ran on
    its own connection left the store below `engram_core.LATEST_SCHEMA_VERSION` (S-2, #2652). The message names the
    cause: "pre-migration backup failed: <error>" (no rung ran) or "migration rung N (<what it is>) raised:
    <error>" (the rungs before N landed; N and the later ones did not). Raised before the client-read connection
    opens and before the socket is bound, so a refusal binds nothing. main() maps it to EXIT_SETUP_FAILED (7),
    which the supervisor retries with back-off (it is not in any restart-prevent list).

    The message is bounded as a whole (SETUP_FAILED_MESSAGE_CHARS), whatever its parts add up to."""

    def __init__(self, message: str = "") -> None:
        message = str(message)
        if len(message) > SETUP_FAILED_MESSAGE_CHARS:
            message = message[:SETUP_FAILED_MESSAGE_CHARS - 3] + "..."
        super().__init__(message)


class OwnerStoreLockDirUnusable(RuntimeError):
    """Raised by EngramdOwner.start() when the store-maintenance lock directory (`<store>.maint.lockdir`)
    cannot be used for a cause a retry cannot clear: a planted symlink or non-directory at the name, a
    foreign owner, a mode that cannot be tightened, permission denied or a read-only filesystem creating
    it, or any other unrecognised error (the message names the errno). A retryable resource errno is
    OwnerStoreMaintenance (6) instead. Nothing is held; retrying cannot fix these. main() maps it to EXIT_PATH_NOT_REGULAR (4), which the unit does not restart; the
    message carries the lock directory's path. A held lock is OwnerStoreMaintenance (6) instead."""


class OwnerStorePathNotRegular(RuntimeError):
    """Raised when the store path (<ENGRAM_HOME>/knowledge.db) exists and is not
    a regular file (#3753): a FIFO (a read-only open would wait for a writer
    forever), a directory, a socket or a device. A symlink is followed, so one
    to a regular file is fine and one to a FIFO is refused. A separate class
    from OwnerStoreBehindSchema (not a subclass, so neither handler can shadow
    the other): main() maps it to EXIT_PATH_NOT_REGULAR, which the unit does not
    restart, because retrying cannot fix a planted path."""


# S-2 (#2652): the refusal text is a LOG line and an exit reason, so it is bounded and carries no path and
# no store content beyond a short sanitized excerpt of the error that caused it.
_SETUP_FAILED_TAIL = "Nothing was bound; the supervisor retries with back-off."
SETUP_REASON_EXCERPT_CHARS = 200
SETUP_FAILED_MESSAGE_CHARS = 500


def _capped_reason(text: str, home) -> str:
    """`text` made safe to put in a refusal: the home directory spelled `<home>`, any other path-shaped token
    spelled `<path>`, only printable characters, at most SETUP_REASON_EXCERPT_CHARS long (a cut ends in `...`).
    A thin call: the ONE capping function is `engram_core.capped_for_agent` (the server's refusal uses it too)."""
    import engram_core

    return engram_core.capped_for_agent(text, home, SETUP_REASON_EXCERPT_CHARS)


def _file_kind(mode: int) -> str:
    for name, test in (("fifo", stat.S_ISFIFO), ("directory", stat.S_ISDIR),
                       ("socket", stat.S_ISSOCK), ("character device", stat.S_ISCHR),
                       ("block device", stat.S_ISBLK)):
        if test(mode):
            return name
    return "other non-regular file"


def _refuse_non_regular_store(store_path) -> None:
    """Raise OwnerStorePathNotRegular if `store_path` exists and is not a regular file (#3753,
    #3785). The ONE store-path predicate: `_connect_store_ro` (start) and
    `check_start_refusals` (`--preflight`) both call it.

    Classified by the core `check_store_path` (#3962): `lstat` then `stat`, which FOLLOWS
    symlinks and does not block on a FIFO. A symlink to a regular file is accepted, a symlink
    to a FIFO is refused. A missing or uncheckable path (an unsearchable parent, ENOTDIR, a
    dangling link, a symlink loop) passes (it is not a blocking object; the caller reports it).
    There is no `resolve()`: on Python <= 3.12 it raised RuntimeError on a symlink loop, which
    escaped as a traceback at owner start; a loop now passes like every other uncheckable path
    (as it already did on 3.14). Pure: no mutation."""
    try:
        check_store_path(store_path)
    except StoreNotAStore as exc:
        raise OwnerStorePathNotRegular(
            f"the store path {store_path} is not a regular file (it is a {_file_kind(exc.st_mode)}); "
            f"refusing to open it: a read-only open of a FIFO would block forever"
        ) from None
    except (FileNotFoundError, StoreUncheckable):
        return


SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"


# S-2 (#2652): what makes a database an ENGRAM store for the pre-gate. A bare `nodes` table is not enough (graph
# and tree apps have one; security read 6309047114): the base columns every ENGRAM `nodes` table has had since the
# first schema, and the `edges` table that references it, with its base columns.
_ENGRAM_NODES_COLUMNS = frozenset({"id", "type", "claim", "created_at", "source_url", "source_title"})
_ENGRAM_EDGES_COLUMNS = frozenset({"source_id", "target_id", "relation", "created_at"})


def _has_engram_marker_tables(conn) -> bool:
    """True iff `conn`'s database has the ENGRAM `nodes` table (all of `_ENGRAM_NODES_COLUMNS`) AND the `edges`
    table (all of `_ENGRAM_EDGES_COLUMNS`). Reads `PRAGMA table_info`, which writes nothing."""
    for table, needed in (("nodes", _ENGRAM_NODES_COLUMNS), ("edges", _ENGRAM_EDGES_COLUMNS)):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not needed <= columns:
            return False
    return True


def _require_engram_store_for_setup(store_path) -> None:
    """The PRE-gate of a start with `engramd.setup_via_owner` ON (S-2, #2652): refuse
    (OwnerStoreBehindSchema, exit 5) anything that is not an existing ENGRAM store, and pass a store that is
    merely BEHIND, because the owner is about to migrate it (the version comparison runs after setup).

    Keeps what `_require_store_schema_current` refuses, except the comparison: (a) a missing file; (b) a file
    whose first 16 bytes are not the SQLite header (a plain file read, never sqlite3); (c) a SQLite file that is not
    an ENGRAM store: no `nodes` table with ENGRAM's base columns, or no `edges` table with ENGRAM's base columns
    (`_has_engram_marker_tables`; a bare `nodes` table is not enough, graph apps have one; `user_version` is NOT
    used, foreign apps set it too, and a foreign database must never get an ENGRAM schema written into it).
    A store AHEAD of this code passes, as it does the flag-OFF gate: only a store BEHIND is migrated; the always-run
    self-heals of the setup run on an ahead store exactly as the server runs them on every start. A non-regular path is refused first
    (OwnerStorePathNotRegular), because reading a FIFO would block. Creates and writes nothing.

    The marker probe opens the file `mode=ro&immutable=1`: a plain `mode=ro` open of a database with a WAL may
    attempt WAL recovery and leave a trace (a -wal/-shm sidecar) beside a FOREIGN file. `immutable=1` is safe HERE
    only because the owner holds the store-maintenance lock and does not yet serve the store. Its limit, stated:
    it reads the main file alone, so a store whose first-ever tables are still only in an uncheckpointed WAL
    reads as "not an ENGRAM store" (exit 5, retried by the supervisor once a checkpoint has landed)."""
    _refuse_non_regular_store(store_path)
    try:
        present = Path(store_path).exists()
    except OSError as exc:
        raise OwnerStoreBehindSchema(
            f"cannot stat the store at {store_path} ({type(exc).__name__}: {exc})"
        ) from exc
    if not present:
        raise OwnerStoreBehindSchema(
            f"no knowledge.db at {store_path}: the store has not been created yet; run the first-session "
            f"bootstrap and the supervisor will retry"
        )
    try:
        with open(store_path, "rb") as fh:
            header = fh.read(len(SQLITE_HEADER_MAGIC))
    except OSError as exc:
        raise OwnerStoreBehindSchema(
            f"cannot open the store at {store_path} to identify it ({type(exc).__name__}: {exc})"
        ) from exc
    if header != SQLITE_HEADER_MAGIC:
        raise OwnerStoreBehindSchema(
            f"the store at {store_path} is not a valid, intact SQLite database (its header is not an SQLite header)"
        )
    conn = None
    try:
        conn = _connect_store_ro(store_path, immutable=True)
        has_nodes = _has_engram_marker_tables(conn)
    except sqlite3.Error as exc:
        raise OwnerStoreBehindSchema(
            f"the store at {store_path} is not a valid, intact SQLite database ({type(exc).__name__}: {exc})"
        ) from exc
    finally:
        if conn is not None:
            conn.close()
    if not has_nodes:
        raise OwnerStoreBehindSchema(
            f"the database at {store_path} is not an ENGRAM store (no `nodes` and `edges` tables with ENGRAM's columns); the owner "
            f"leaves it untouched and writes no schema into it"
        )


def _connect_store_ro(store_path, *, immutable: bool = False, busy_seconds: float = 5.0) -> "sqlite3.Connection":
    """A `mode=ro` URI connection to the store: never creates the file, never
    writes. The one place the owner opens the store read-only (the start-time
    schema gate and the read-template classification both go through it).

    Refuses (OwnerStorePathNotRegular, via `_refuse_non_regular_store`) anything that is
    not a regular file BEFORE connecting: a read-only open (O_RDONLY) of a FIFO blocks
    until a writer appears, so the check must not be left to sqlite (every earlier store
    open here was read-write, which fails at once on a FIFO). A missing path is left to
    the caller's own 'no knowledge.db' branch (sqlite then fails fast on it)."""
    _refuse_non_regular_store(store_path)
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"  # immutable: only the S-2 pre-gate, see there
    return sqlite3.connect(Path(store_path).absolute().as_uri() + suffix, uri=True, timeout=busy_seconds)


# #5318: the directory this owner was started from, which tells the plugin bundle from the source tree.
_OWNER_TREE_DIR = Path(__file__).resolve().parent


def _behind_schema_remedy(store_path) -> str:
    """The next action for this install shape (engramd_remedy). A failure to detect it must never replace
    the refusal, so any exception gives the unknown-shape wording with both generic steps."""
    try:
        import engramd_remedy

        return engramd_remedy.remedy_text(store_path, env=os.environ, pid=os.getpid(), tree_dir=_OWNER_TREE_DIR)
    except Exception:
        return ("shape unknown: tree, launcher. First migrate the store: restart whatever runs server.py, then "
                "call any engram tool. Then restart the owner the way it was started")


def _require_store_schema_current(store_path) -> None:
    """Refuse (OwnerStoreBehindSchema) unless `store_path` exists and its
    `PRAGMA user_version` is >= `engram_core.LATEST_SCHEMA_VERSION` (#3753).

    Reads the version on a `mode=ro` URI connection, never a read-write one,
    so a missing file is not created as a side effect (a WAL-mode store may
    still gain -wal/-shm sidecars (no row data) from the probe; `immutable=1` is NOT
    used because a version bump still in the WAL would then read stale). `>=` passes: an older
    owner on a newer store is the upgrade-restart case. The required version
    is read from engram_core at CALL time (module attribute, not a copy), so
    the migration code and this gate share one constant."""
    # The one place start() pays for the engram_core import (_engram_core avoids it until
    # the first typed op). A missing dependency must refuse cleanly, not traceback: it is
    # reported as OwnerStoreBehindSchema, so main() gives it the same retryable exit code.
    # A distinct class was judged not worth a second exit code for an install fault the
    # supervisor's bounded retry handles the same way.
    try:
        import engram_core
    except ImportError as exc:
        raise OwnerStoreBehindSchema(
            f"cannot check the store's schema version: import of engram_core failed "
            f"({type(exc).__name__}: {exc}); the owner's runtime is incomplete"
        ) from exc

    required = engram_core.LATEST_SCHEMA_VERSION
    try:
        present = Path(store_path).exists()
    except OSError as exc:
        raise OwnerStoreBehindSchema(
            f"cannot stat the store at {store_path} ({type(exc).__name__}: {exc}); "
            f"requires schema version {required}"
        ) from exc
    if not present:
        raise OwnerStoreBehindSchema(
            f"no knowledge.db at {store_path}: the store has not been created or migrated yet "
            f"(this owner requires schema version {required}); run the migration "
            f"(any ENGRAM session start does) and the supervisor will retry"
        )
    conn = None
    try:
        conn = _connect_store_ro(store_path)
        found = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            # Retryable and NOT evidence the store is behind: a migration may hold the lock.
            raise OwnerStoreBehindSchema(
                f"the store at {store_path} is locked/busy ({exc}); a migration may be running, "
                f"so its schema version could not be read; the supervisor will retry "
                f"(this owner requires schema version {required})"
            ) from exc
        raise OwnerStoreBehindSchema(
            f"cannot open the store at {store_path} to read its schema version "
            f"({type(exc).__name__}: {exc}); this owner requires schema version {required}"
        ) from exc
    except sqlite3.Error as exc:
        raise OwnerStoreBehindSchema(
            f"the store at {store_path} is not a valid, intact SQLite database "
            f"({type(exc).__name__}: {exc}); its schema version cannot be read "
            f"(this owner requires schema version {required})"
        ) from exc
    finally:
        if conn is not None:
            conn.close()
    if found < required:
        raise OwnerStoreBehindSchema(
            f"the store at {store_path} is at schema version {found}, but this owner requires "
            f"{required}. {_behind_schema_remedy(store_path)}"
        )


def _require_sqlite_setlimit(conn_cls=None, module=None) -> None:
    """Fail closed unless sqlite3 offers `Connection.setlimit` and
    `SQLITE_LIMIT_LENGTH`.

    #3349: both are "Added in version 3.11" (Python sqlite3 docs); on 3.10
    the `setlimit` call in start() would raise AttributeError mid-start,
    after files and connections were already opened. Checked by FEATURE,
    not by sys.version_info. `conn_cls` / `module` are injection seams for
    tests (a C type cannot be delattr'd); they default to the real
    sqlite3 at call time.
    """
    if module is None:
        module = sqlite3
    if conn_cls is None:
        conn_cls = module.Connection
    if not hasattr(conn_cls, "setlimit") or not hasattr(module, "SQLITE_LIMIT_LENGTH"):
        raise OwnerPythonTooOld(
            "engramd owner requires Python 3.11+ (sqlite3.Connection.setlimit and "
            "SQLITE_LIMIT_LENGTH, which bound client-read result size, were added "
            f"in 3.11); running Python {sys.version.split()[0]}. Refusing to start "
            "rather than serve reads without the size bound (#3349)."
        )


class _SnapshotDeadlineExceeded(Exception):
    """Internal-only control-flow signal (#3194 round 2) -- raised by
    `_handle_snapshot()`'s `progress` callback (passed to
    `sqlite3.Connection.backup()`) once `time.monotonic()` passes the
    request's (possibly method-extended) deadline mid-backup, and caught
    inside `_handle_snapshot()` itself; it never escapes that method or
    reaches a caller. Deliberately NOT a subclass of sqlite3.Error --
    `backup()` propagates a callback's raise cleanly out
    (dispatching-agent-measured, restated in the fairy handoff), and this
    must be caught by its OWN except clause, distinct from the existing
    `except sqlite3.Error` around the whole snapshot attempt, so a genuine
    sqlite3 failure and a deliberate deadline abort are never confused
    with each other."""


class _FinalizeOutcome:
    """Lock-guarded, per-call commit-state machine for the bounded
    finalize worker (#3194 round 5, Borges's revised ruling, point 4).
    One instance per `snapshot()` call -- never shared across calls or
    owned by the EngramdOwner instance itself, unlike
    `SNAPSHOT_FINALIZE_SLOTS`'s shared semaphore. States: `"pending"` ->
    `"committing"` -> `"committed"` / `"aborted"`, plus `"abandoned"` (a
    request-thread-only transition out of `"pending"`, distinct from the
    worker's own `"aborted"` -- see `_handle_snapshot()`'s own docstring
    for why the two are kept separate rather than collapsed into one).

    Plain string states, not an enum, matching this module's existing
    style (`"rejected"`, `"deadline_exceeded"`, etc. are module-level
    string literals already, not enum members).

    `lock` guards every read AND write of `state`/`reason` -- both the
    worker thread and the request thread touch this object, and the whole
    point of the commit protocol is that the two must never observe or
    mutate `state` without holding this lock. `event` is set exactly once,
    by the worker, in its own outer `finally`, on every exit path
    (committed or aborted) -- it is what the request thread waits on,
    bounded by the call's EXECUTION deadline (request deadline minus
    SNAPSHOT_RESPONSE_RESERVE, round 6), rather than joining
    the worker thread directly (see `_handle_snapshot()`'s docstring for
    why a bare `.join()` would defeat the whole response-time bound)."""

    __slots__ = ("state", "reason", "lock", "event")

    def __init__(self) -> None:
        self.state = "pending"
        self.reason: str | None = None
        self.lock = threading.Lock()
        self.event = threading.Event()


# ---------------------------------------------------------------------------
# Socket path / ENGRAM_HOME resolution -- replicated from
# engramd_client._resolve_socket_path's exact logic (see module docstring's
# "Socket path resolution" section for why this is a replication, not an
# import of that private function).
# ---------------------------------------------------------------------------


def _resolve_engram_home(engram_home: str | Path | None) -> Path:
    """Returns an ABSOLUTE path (#3152 item 2, mirroring engram-surface-daemon.py's own gh#2695 hardening --
    see that module's `_resolve_engram_home()` docstring), by two different rules (#3863 step 2):

      * the ENVIRONMENT branch (`engram_home` is None) REFUSES a RELATIVE ENGRAM_HOME: it raises ValueError
        naming the value, via engram_home_resolver.engram_home(). A relative value from two different launch
        CWDs would bind two different sockets -- "one owner per seat" (contract item 1) fails silently, since
        the liveness/staleness check in start() compares socket PATHS, not resolved identities -- and
        anchoring it at the cwd (abspath) still gives two sockets, so refusal is the only fix;
      * the EXPLICIT-ARGUMENT branch is a programmatic caller's own path and is unchanged: it is made
        absolute against the cwd with `os.path.abspath()`, not `Path.resolve()`, deliberately (it does NOT
        resolve symlinks, so an intermediate symlinked ENGRAM_HOME component keeps resolving the way it always
        has; `.resolve()` would be a second, unrelated behavior change)."""
    if engram_home is not None:
        return Path(os.path.abspath(str(engram_home)))
    # #3863 step 2 (the rulings: engram_home_resolver's docstring): the env branch REFUSES a relative value (a
    # ValueError naming it) instead of anchoring it at the cwd: "one owner per seat" is met only by refusal,
    # since abspath still gives two sockets for two launch cwds.
    return engram_home_resolver.engram_home()


def _rejected_wire(rejected: ec.Rejected) -> dict:
    """Translate an engramd_client.Rejected dataclass into the wire dict
    shape ({"status": "rejected", "reason": ..., "detail": ...,
    "remedy": ...}) -- used for both the contract-version handshake
    rejection (which check_contract_version() already returns as a
    Rejected) and nowhere else; every other rejection in this module is
    built as a plain dict directly at its call site."""
    return {
        "status": "rejected",
        "reason": rejected.reason,
        "detail": rejected.detail,
        "remedy": rejected.remedy,
    }


# ---------------------------------------------------------------------------
# The client-read connection's authorizer floor (#2652 Phase-1 Unit 4b,
# issue #3195) -- docs/internal/2652-security-slice-design.md SS3.1, SS4.
# ---------------------------------------------------------------------------

# Baseline allowlist, DERIVED by measurement rather than copied verbatim
# from the design doc's own cited names (see the module docstring's "A
# measured..." section and the fairy handoff / PR body for the full
# measurement output). A representative SELECT against ENGRAM's real
# nodes/edges schema (a WHERE clause, a LIKE predicate, a projection
# touching several columns) was run under an AUDITING authorizer that
# logs every action_code it is asked about, against a fixture DB built
# from the real DDL (src/engram/engram_core.py's `CREATE TABLE nodes` /
# `CREATE TABLE edges`). Only three actions fired: SQLITE_SELECT,
# SQLITE_READ (once per column touched), and SQLITE_FUNCTION (LIKE's
# implicit function call). Nothing beyond these three fired for an
# ordinary read; if a future caller's read pattern fires something else,
# that is real information to report, not a signal to silently widen this
# allowlist.
CLIENT_READ_ALWAYS_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
)

# Read-form pragmas the client-read floor admits. `user_version` is the
# harmless schema-version probe. `data_version` (#3665, U6b) was added as a
# MEASURED widening: SQLite's fts5vocab virtual table runs
# `PRAGMA data_version` internally on every scan, so the typed `df` method
# (a document-frequency lookup over nodes_fts_vocab) cannot run on this
# connection without it. Rulings: design seat (#3665 comment 6124428822) --
# typed owner method `df`, and allow `data_version` in READ form only;
# security seat (#3665 comment 6124451743) -- no hold; measured on Linux /
# SQLite 3.45.1, `data_version` is the only new pragma and adds zero new
# action codes. Residual, accepted: a coarse write-timing oracle -- an int
# counter that changes when ANOTHER connection commits, carrying no store
# content. Any further name needs the same measurement discipline as the
# baseline above (measure what fires, record it, get the security seat's
# read); it is not a free edit. The write form stays denied by the
# `arg2 is not None` guard in `_client_read_authorizer`.
CLIENT_READ_PRAGMA_ALLOWLIST = frozenset({"user_version", "data_version"})


def _client_read_authorizer(action_code, arg1, arg2, db_name, trigger_or_view):
    """The restrictive floor -- set ONCE on `_client_read_conn` at
    connection-open time in `start()` and NEVER swapped, toggled, or reset
    for any operation (docs/internal/2652-security-slice-design.md SS3.1, Mira's
    revision-5 ruling: "no authorizer swapping"). Allows the measured
    baseline read action set; denies everything else, with two explicit,
    measured exceptions for PRAGMA and TRANSACTION below."""
    if action_code in CLIENT_READ_ALWAYS_ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK

    if action_code == sqlite3.SQLITE_PRAGMA:
        # P16 (docs/internal/2652-security-slice-design.md SS4, quoted in the fairy
        # spec): a naive "allow by name at arg1" lets a PRAGMA WRITE
        # through, because arg1 carries the pragma's NAME for both a read
        # and a write -- only arg2 (the assigned value) distinguishes
        # them, and it is None for a read. Deny outright whenever arg2 is
        # not None, REGARDLESS of whether arg1 is allowlisted -- test 11's
        # mutation (dropping this clause) exists to catch exactly this
        # ordering regressing.
        if arg2 is not None:
            return sqlite3.SQLITE_DENY
        if arg1 in CLIENT_READ_PRAGMA_ALLOWLIST:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    if action_code == sqlite3.SQLITE_TRANSACTION:
        # A bare autocommit SELECT never needs a transaction, so the
        # client-read connection never allows one "just in case". (An
        # earlier draft of this comment justified the denial by contrast
        # with the owner-internal connection allowing SQLITE_TRANSACTION
        # for snapshot()'s BEGIN DEFERRED read-mark -- that read-mark
        # never existed on this build's snapshot() RPC; see
        # docs/internal/2652-security-slice-design.md SS3.1 revision 6.)
        return sqlite3.SQLITE_DENY

    return sqlite3.SQLITE_DENY


def _owner_internal_authorizer(action_code, arg1, arg2, db_name, trigger_or_view):
    """Set explicitly on `_owner_conn` -- PERMISSIVE (allows everything)
    BY DESIGN, not left authorizer-less. This callback is NOT a security
    boundary -- `_client_read_authorizer` above is where that boundary
    lives; this one is a placeholder for future owner-internal
    operations.

    NOT exercised by any test in this build: `snapshot()`'s `.backup()`
    call never consults an authorizer at all (measured -- see "A
    measured, load-bearing surprise" in the module docstring), so this
    callback's own behavior is currently unfalsifiable. (Mira's review of
    PR #3221 measured this directly: removing this `set_authorizer` call
    entirely leaves every test green. An earlier version of this
    docstring claimed the opposite -- that this authorizer was needed to
    make test 17 falsifiable -- which was true only under the design
    doc's now-retracted BEGIN/READ/COMMIT requirement; see
    docs/internal/2652-security-slice-design.md SS3.1 revision 6.)"""
    return sqlite3.SQLITE_OK


# ---------------------------------------------------------------------------
# Resource bounds on the client-read connection (SS4: three axes, no one
# of them sufficient alone -- see the module docstring's "Resource
# bounds" section for the full reasoning).
# ---------------------------------------------------------------------------

# Measured (see the PR body / fairy handoff for the full measurement
# output): against a fixture DB built from ENGRAM's real nodes/edges
# schema, an expensive WITH RECURSIVE query (~0.3s unbounded) aborted
# within single-digit microseconds of its deadline at candidate n=100,
# 500, and 1000 alike; a cheap single-row SELECT showed no measurable
# overhead at any of the three. 1000 is chosen for the lowest
# per-instruction-check overhead on a legitimate long read, since all
# three candidates were otherwise indistinguishable at this query's
# instruction density.
PROGRESS_HANDLER_INSTRUCTION_COUNT = 1000

# Measured (see the PR body / fairy handoff): the real, live
# ~/.engram/knowledge.db ($ENGRAM_HOME) (3,324 rows in `nodes`, per the fairy spec) has
# max LENGTH(embedding)=8,474B, max LENGTH(metadata)=21,272B,
# max LENGTH(claim)=2,462B. 2,000,000 gives ~94x headroom over the
# largest of those (metadata) -- room for embedding-dimension growth and
# larger metadata blobs -- while still bounding a zeroblob-style
# single-value allocation (SS4: a progress handler armed with NO setlimit
# lets an 8 MiB zeroblob return in full, 0 progress callbacks -- measured
# again in this build's test 19 control).
CLIENT_READ_LIMIT_LENGTH = 2_000_000


def _arm_read_deadline(
    conn: sqlite3.Connection,
    deadline: float,
    *,
    n: int = PROGRESS_HANDLER_INSTRUCTION_COUNT,
    stopped: "list | None" = None,
) -> None:
    """Install a progress_handler on `conn` that aborts (SQLite treats any
    truthy return from the callback as an interrupt request, raising
    sqlite3.OperationalError("interrupted") from the in-flight statement)
    once `deadline` -- an ABSOLUTE time.monotonic() value -- has passed.

    `deadline` is ALWAYS an explicit parameter, never a connection-level
    stored timer or a module constant: this is designed to accept
    whatever deadline the eventual client-dispatch path passes in (U4a's
    end-to-end request deadline, issue #3194 / PR #3201, once wired --
    see docs/internal/2652-security-slice-design.md SS4's own wording: "the
    progress_handler must stop against the SAME request deadline, passed
    in -- not an independent timer or constant"). No caller exists yet in
    this build (no operation in `_dispatch()` reaches `_client_read_conn`
    at all), so this build's own tests call this helper directly with an
    explicit deadline rather than going through the socket.

    `stopped`, if given, gets an entry each time the handler interrupts a statement, so a caller can tell even when the
    code running the statement swallowed the error (#5438).
    """

    def _check() -> int:
        if time.monotonic() < deadline:
            return 0
        if stopped is not None and not stopped:
            stopped.append(True)
        return 1

    conn.set_progress_handler(_check, n)


# ---------------------------------------------------------------------------
# Read-template registry wiring (U4c, #3196). Resolved and loaded in start(),
# BEFORE the socket is bound; the owner gains NO socket operation from it.
# ---------------------------------------------------------------------------

READ_TEMPLATES_FILENAME = "engramd_read_templates.json"


# Inline copy, not an import: no existing tree-root module can host it (engram_core is imported lazily on purpose, see _engram_core), and a new one is a new shippable for one caller.
# Pinned identical to every other copy by tests/test_bounded_sibling_lookups_3983.py.
def _bounded_parents(here):
    """Directories to search for a sibling runtime file: `here`'s own directory
    up to and INCLUDING its own tree root, nearest first, never above it (#3983).
    The tree root is the nearest ancestor holding engram_core.py (the plugin root
    installed, src/engram/ in a source checkout; an essential-tier file, so every
    build ships it).  server.py is no marker: viz/server.py exists.  With no
    engram_core.py above, only the own directory and its parent are searched
    (the conservative case).  An unreadable directory is skipped
    (never taken for the root), so the walk still ends at the first readable root."""
    chain = []
    for d in here.parents:
        chain.append(d)
        try:
            if (d / "engram_core.py").exists():
                return chain
        except OSError:
            continue  # unreadable: not a root we can see; keep climbing
    return chain[:2]


def _find_read_templates_path() -> "Path | None":
    """Locate the committed template list WITHOUT assuming the source
    layout (project CLAUDE.md, "Plugin build restructures code paths"):
    the file BESIDE this module first, then `$CLAUDE_PLUGIN_ROOT`, then the
    nearest ancestor of this module that actually contains the file, stopping
    at this module's own tree root (#3983) -- never a fixed `parents[N]`. The data file ships beside the module in both the
    source and the flattened plugin layouts, so a stale CLAUDE_PLUGIN_ROOT
    must not override it. None if it cannot be found (the registry is then
    EMPTY: everything refused)."""
    sibling = Path(__file__).resolve().with_name(READ_TEMPLATES_FILENAME)
    if sibling.is_file():
        return sibling
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if root:
        cand = Path(root) / READ_TEMPLATES_FILENAME
        if cand.is_file():
            return cand
    here = Path(__file__).resolve()
    for d in _bounded_parents(here):  # own tree only, never above its root (#3983)
        cand = d / READ_TEMPLATES_FILENAME
        if cand.is_file():
            return cand
    return None


def _read_install_tier(engram_home: Path) -> "str | None":
    """`install_tier` from `<ENGRAM_HOME>/config.json`; None if absent or
    unreadable (which `resolve_dynamic_flag` treats as not-dev). Read through
    `read_regular_text` (#3838): `start()` runs this before the owner serves, and
    a FIFO at config.json would block a plain `read_text` until a writer appeared;
    a non-regular file is an OSError here, i.e. None."""
    try:
        cfg = json.loads(read_regular_text(engram_home / "config.json", encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tier = cfg.get("install_tier") if isinstance(cfg, dict) else None
    return tier if isinstance(tier, str) else None


# ---------------------------------------------------------------------------
# Serialize-once read replies (#3678, U7 cut 2). Each row is JSON-encoded ONCE;
# the response-size bound is counted on those fragments and the reply is
# assembled from the SAME fragments, so the bytes checked are the bytes sent.
# `_assemble_read_ok` reproduces json.dumps's default separators (", " and
# ": ") and ensure_ascii exactly: the wire output is byte-identical to
# json.dumps({"status": "ok", "result": rows}).
# ---------------------------------------------------------------------------

_READ_OK_PREFIX = '{"status": "ok", "result": ['
_READ_OK_SUFFIX = ']}'
_READ_OK_EMPTY_LEN = len('{"status": "ok", "result": []}')


def _assemble_read_ok(fragments: list) -> str:
    return _READ_OK_PREFIX + ", ".join(fragments) + _READ_OK_SUFFIX


class _RenderedReadOk(dict):
    """The `ok` reply of `read`, as the dict callers have always seen, carrying
    the exact wire text built from the size-checked fragments. `_handle_connection`
    sends `wire_text` instead of serializing the dict again. Do not mutate the
    dict after construction: `wire_text` is a copy and would not follow."""

    def __init__(self, rows: list, wire_text: str) -> None:
        super().__init__(status="ok", result=rows)
        self.wire_text = wire_text


def _render_read_rows(outcome) -> "tuple[dict, int]":
    """-> (reply, counted bytes). `reply` is a `_RenderedReadOk`, or the same
    rejection dict as before (unsupported cell type; over MAX_READ_RESPONSE_BYTES).
    The count keeps the old per-row allowance (+2 per row for the separator)."""
    rows, fragments = [], []
    wire_bytes = _READ_OK_EMPTY_LEN
    for row in outcome:
        cells = list(row)
        for cell in cells:
            if cell is not None and type(cell) not in (int, float, str):
                return {
                    "status": "rejected",
                    "reason": "unsupported_value_type",
                    "detail": f"a result cell has type {type(cell).__name__}; only None/int/float/str are served",
                    "remedy": "select a text/number projection of the column, or extend the read contract deliberately",
                }, wire_bytes
        fragment = json.dumps(cells)
        wire_bytes += len(fragment) + 2
        if wire_bytes > MAX_READ_RESPONSE_BYTES:
            return {
                "status": "rejected",
                "reason": "result_too_large",
                "detail": f"the result is over {MAX_READ_RESPONSE_BYTES} bytes serialised (stopped counting at {wire_bytes}); nothing was sent",
                "remedy": "this is a property of the statement and the data, not an outage -- do NOT restart the owner; narrow the statement (LIMIT / fewer columns) or ask for a paged read",
            }, wire_bytes
        rows.append(cells)
        fragments.append(fragment)
    return _RenderedReadOk(rows, _assemble_read_ok(fragments)), wire_bytes


def _df_rejection(reason: str, detail: str, remedy: str) -> dict:
    return {"status": "rejected", "reason": reason, "detail": detail, "remedy": remedy}


def _df_param_refusal(params) -> "dict | None":
    """Validate a `df` request; None = valid, else the wire rejection. EACH
    violation has its own named reason. Check order (the first violated wins):
    shape, list, empty, too many, then per element in index order: not-str,
    empty, too long (UTF-8 bytes). Touches no connection."""
    if not isinstance(params, dict) or set(params) != {"terms"}:
        return _df_rejection(
            "df_params_shape",
            "df params must be a dict with exactly the key 'terms'",
            "send {'terms': [<str>, ...]} and no other key",
        )
    terms = params["terms"]
    if not isinstance(terms, list):
        return _df_rejection(
            "df_terms_not_list", f"'terms' must be a list, got {type(terms).__name__}", "send 'terms' as a list of strings"
        )
    if not terms:
        return _df_rejection("df_terms_empty", "'terms' is an empty list", "send at least one term")
    if len(terms) > DF_TERMS_MAX:
        return _df_rejection(
            "df_terms_too_many",
            f"'terms' has {len(terms)} entries; the maximum is {DF_TERMS_MAX}",
            f"split the batch into requests of at most {DF_TERMS_MAX} terms",
        )
    for i, term in enumerate(terms):
        if not isinstance(term, str):
            return _df_rejection(
                "df_term_not_str", f"terms[{i}] is {type(term).__name__}, not a string", "send every term as a string"
            )
        if term == "":
            return _df_rejection("df_term_empty", f"terms[{i}] is the empty string", "drop empty terms before sending")
        if len(term.encode("utf-8", "surrogatepass")) > DF_TERM_MAX_BYTES:
            return _df_rejection(
                "df_term_too_long",
                f"terms[{i}] exceeds {DF_TERM_MAX_BYTES} UTF-8 bytes",
                f"terms are capped at {DF_TERM_MAX_BYTES} bytes; drop or shorten the term",
            )
    return None


def _chain_param_refusal(params) -> "dict | None":
    """Validate a `chain` request; None = valid, else the wire rejection. EACH
    violation has its own named reason. Check order (the first violated wins):
    shape, node_id type, node_id empty, node_id too long (UTF-8 BYTES, counted
    with surrogatepass so a lone surrogate is measured rather than raising),
    node_id not encodable (a lone surrogate cannot be bound as a SQL parameter),
    max_depth type (bool is not an int), max_depth negative. A `max_depth` above
    CHAIN_MAX_DEPTH_CAP is NOT a violation: it is clamped by the handler.
    Touches no connection; the node id is never echoed into a detail."""
    if not isinstance(params, dict) or set(params) != {"node_id", "max_depth"}:
        return _df_rejection(
            "chain_params_shape",
            "chain params must be a dict with exactly the keys 'node_id' and 'max_depth'",
            "send {'node_id': <str>, 'max_depth': <int>} and no other key",
        )
    node_id, max_depth = params["node_id"], params["max_depth"]
    if not isinstance(node_id, str):
        return _df_rejection(
            "chain_node_id_not_str", f"'node_id' must be a string, got {type(node_id).__name__}", "send 'node_id' as a string"
        )
    if node_id == "":
        return _df_rejection("chain_node_id_empty", "'node_id' is the empty string", "send a node id")
    if len(node_id.encode("utf-8", "surrogatepass")) > CHAIN_NODE_ID_MAX_BYTES:
        return _df_rejection(
            "chain_node_id_too_long",
            f"'node_id' exceeds {CHAIN_NODE_ID_MAX_BYTES} UTF-8 bytes",
            f"node ids are capped at {CHAIN_NODE_ID_MAX_BYTES} bytes; send the real id",
        )
    try:
        node_id.encode("utf-8")
    except UnicodeEncodeError:
        return _df_rejection(
            "chain_node_id_not_utf8",
            "'node_id' contains a lone surrogate, which cannot be encoded as UTF-8",
            "send a node id that is valid text",
        )
    if isinstance(max_depth, bool) or not isinstance(max_depth, int):
        return _df_rejection(
            "chain_max_depth_not_int", f"'max_depth' must be an integer, got {type(max_depth).__name__}", "send 'max_depth' as an int"
        )
    if max_depth < 0:
        return _df_rejection("chain_max_depth_negative", "'max_depth' is negative", "send 0 or a positive depth")
    return None


def _cbt_param_refusal(params) -> "dict | None":
    """Validate a `confidence_by_type` request; None = valid, else the wire rejection. EACH
    violation has its own named reason; nothing the caller sent is echoed. Check order (the
    first violated wins): shape (a dict with exactly the key 'modes'), modes not a list, modes
    empty, modes longer than CBT_MAX_MODES (refused, never clamped: section 3.6); then ONE pass
    over the elements in list order, each checked not-str -> unknown -> duplicate-of-an-earlier-
    element (the element's type is checked BEFORE its membership test, so a list / dict element
    cannot raise). Touches no connection."""
    if not isinstance(params, dict) or set(params) != {"modes"}:
        return _df_rejection(
            "cbt_params_shape",
            "confidence_by_type params must be a dict with exactly the key 'modes'",
            "send {'modes': [<str>, ...]} and no other key",
        )
    modes = params["modes"]
    if not isinstance(modes, list):
        return _df_rejection(
            "cbt_modes_not_list", f"'modes' must be a list, got {type(modes).__name__}", "send 'modes' as a list of strings"
        )
    if not modes:
        return _df_rejection("cbt_modes_empty", "'modes' is empty", "send at least one mode")
    if len(modes) > CBT_MAX_MODES:
        return _df_rejection(
            "cbt_modes_too_many",
            f"'modes' has more than {CBT_MAX_MODES} entries",
            f"send at most {CBT_MAX_MODES} modes; the request is refused, not shortened",
        )
    # CBT_MODES, not engram_stats.STATS_MODES: validation must not import the runtime.
    seen: list = []
    for i, mode in enumerate(modes):
        if not isinstance(mode, str):
            return _df_rejection(
                "cbt_mode_not_str", f"modes[{i}] is {type(mode).__name__}, not a string", "send every mode as a string"
            )
        if mode not in CBT_MODES:
            return _df_rejection(
                "cbt_mode_unknown", f"modes[{i}] is not a known mode", f"known modes: {', '.join(CBT_MODES)}"
            )
        if mode in seen:
            return _df_rejection("cbt_mode_duplicate", f"modes[{i}] repeats an earlier entry", "send each mode once")
        seen.append(mode)
    return None


def _engram_core(home):
    """Import `engram_core` LAZILY, on the first `chain` / `confidence_by_type` request. It is
    large, and the owner's startup must not pay for it. Measured: importing it opens no
    database, creates no file and starts no thread (its one process-level effect is
    `os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "1")`); cells pin the first two. It resolves
    from this module's own directory, where the plugin build puts it beside this file.

    `home` is REQUIRED (#3741, Borges Q1): the owner's own ENGRAM home. engram_core resolves
    its paths from the process env at import; the owner's home may differ from that, so every
    call re-points the core at `home` with `engram_core._configure_paths(home)` -- module
    globals only, no database opened, nothing created -- and core (`_get_current_turn` reads
    CONFIG_PATH) and owner share one home by construction. (Re-pointing on every call, not
    only the first, keeps a process that hosts a second owner on another home correct; it is
    idempotent.) `home=None` is a TypeError: an optional home would silently read the
    process-env home's config.json, re-opening the unconfigured path this requirement closes.
    ImportError propagates to the handler, which names it."""
    if home is None:
        raise TypeError("_engram_core requires the owner's home (home=None would read the process-env home)")
    import engram_core

    engram_core._configure_paths(home)
    return engram_core


def _engram_tool_reads(home):
    """Import `engram_tool_reads` (the moved bodies of the tool reads, #5297, #5438) LAZILY, on the first tool-read
    request, after pointing `engram_core` at `home` (`_engram_core`). It imports the family modules but NEITHER `server`
    NOR `fastmcp` (a cell asserts it in a fresh interpreter): the owner must stay free of the MCP stack. ImportError
    propagates to the handler, which names it."""
    _engram_core(home)
    import engram_tool_reads

    return engram_tool_reads


def _engram_tool_writes(home):
    """Import `engram_tool_writes` (the moved bodies of the fourteen in-place-update and edge tools, #5437) LAZILY,
    on the first such request, after pointing `engram_core` at `home`. Like `_engram_tool_reads`, it imports neither
    `server` nor `fastmcp`. ImportError propagates to the handler, which names it."""
    _engram_core(home)
    import engram_tool_writes

    return engram_tool_writes


def _tool_read_param_refusal(name: str, takes_payload: bool, params) -> "dict | None":
    """Validate the wire params of a tool-read method; None = valid. Exactly `{"payload_json": <str>}` for a tool that
    takes one, exactly `{}` for one that takes none; anything else is a named `invalid_params`, and nothing runs."""
    if takes_payload:
        if not isinstance(params, dict) or set(params) != {"payload_json"} or not isinstance(params["payload_json"], str):
            return _df_rejection(
                "invalid_params", f"{name} takes exactly one parameter, payload_json, a string",
                'send {"payload_json": "<the tool\'s argument string>"}')
        return None
    if not isinstance(params, dict) or params:
        keys = sorted(map(str, params)) if isinstance(params, dict) else ["<params>"]
        return _df_rejection(
            "invalid_params", f"{name} takes no parameters; got: " + ", ".join(keys), "send an empty params object")
    return None


def _add_observation_read_param_refusal(name: str, params) -> "dict | None":
    """Validate the wire params of `engram_add_observation_read`; None = valid. Exactly claim, author_id, evidence and
    vectors. `claim` a non-empty string; `author_id` a non-empty string or null; `evidence` an object with exactly one
    of `id` and `url`, a non-empty string. The refusal names the keys at fault, never a value. The `vectors` block is
    checked by `_decode_lent_vectors` and the claim rule that follows it."""
    keys = ("claim", "author_id", "evidence", "vectors")
    params = params if isinstance(params, dict) else {}
    evidence = params.get("evidence")
    faulty = [
        key for key, ok in (
            ("claim", isinstance(params.get("claim"), str) and params["claim"] != ""),
            ("author_id", params.get("author_id") is None or (isinstance(params["author_id"], str) and params["author_id"] != "")),
            ("evidence", isinstance(evidence, dict) and len(evidence) == 1 and next(iter(evidence)) in ("id", "url")
             and isinstance(next(iter(evidence.values())), str) and next(iter(evidence.values())) != ""),
        ) if key in params and not ok
    ]
    unknown = sorted(str(key) for key in params if key not in keys)
    missing = [key for key in keys if key not in params]
    if not (faulty or unknown or missing):
        return None
    parts = ([f"unknown: {', '.join(unknown)}"] if unknown else []) + ([f"missing: {', '.join(missing)}"] if missing else []) \
        + ([f"wrong type or value: {', '.join(faulty)}"] if faulty else [])
    return _df_rejection(
        "invalid_params", f"{name} takes exactly claim, author_id, evidence and vectors ({'; '.join(parts)})",
        'send {"claim": <non-empty string>, "author_id": <non-empty string or null>, '
        '"evidence": {"id": <non-empty string>} or {"url": <non-empty string>}, "vectors": {...}}')


def _add_lesson_read_param_refusal(name: str, params) -> "dict | None":
    """Validate the wire params of `engram_add_lesson_read`; None = valid. Exactly claim (a non-empty string) and
    vectors. The refusal names the keys at fault, never a value."""
    keys = ("claim", "vectors")
    params = params if isinstance(params, dict) else {}
    unknown = sorted(str(key) for key in params if key not in keys)
    missing = [key for key in keys if key not in params]
    faulty = "claim" in params and not (isinstance(params["claim"], str) and params["claim"] != "")
    if not (unknown or missing or faulty):
        return None
    parts = ([f"unknown: {', '.join(unknown)}"] if unknown else []) + ([f"missing: {', '.join(missing)}"] if missing else []) \
        + (["wrong type or value: claim"] if faulty else [])
    return _df_rejection("invalid_params", f"{name} takes exactly claim and vectors ({'; '.join(parts)})",
                         'send {"claim": <non-empty string>, "vectors": {...}}')


def _internal_read_param_refusal(name: str, params) -> "dict | None":
    """The parameter check of the internal read `name`; None = valid. Plain branches and no table, so the telemetry
    gate can follow the call. A name without a check is a KeyError, never another read's check."""
    if name == "engram_add_observation_read":
        return _add_observation_read_param_refusal(name, params)
    if name == "engram_add_lesson_read":
        return _add_lesson_read_param_refusal(name, params)
    raise KeyError(name)


def _embedding_read_param_refusal(name: str, params) -> "dict | None":
    """Validate the two parameter NAMES of an embedding tool read; None = valid. The `vectors` block itself is checked
    by `_decode_lent_vectors`, which names it `invalid_vectors` (a missing one too: the owner has no embedder to fall
    back to)."""
    if isinstance(params, dict) and set(params) <= {"payload_json", "vectors"} \
            and isinstance(params.get("payload_json"), str):
        return None
    return _df_rejection(
        "invalid_params", f"{name} takes exactly two parameters: payload_json, a string, and vectors, an object",
        'send {"payload_json": "<the tool\'s argument string>", "vectors": {...}}')


def _invalid_vectors(detail: str) -> dict:
    return _df_rejection(
        "invalid_vectors", detail,
        'send "vectors": {"model", "available", "texts", "data": [base64 of 384 little-endian float32]}')


def _decode_lent_vectors(block, model: str) -> "tuple[dict | None, dict, bool]":
    """The `vectors` block of an embedding tool read -> (refusal, {text: vector}, available). `model` is the model this
    owner's config names. A refusal never repeats a text or a vector."""
    if not isinstance(block, dict) or set(block) != _VECTOR_BLOCK_KEYS:
        return _invalid_vectors("vectors must be an object with exactly model, available, texts and data"), {}, False
    name, available, texts, data = block["model"], block["available"], block["texts"], block["data"]
    if not isinstance(name, str) or not isinstance(available, bool):
        return _invalid_vectors("model must be a string and available a boolean"), {}, False
    if not isinstance(texts, list) or not isinstance(data, list) or len(texts) != len(data):
        return _invalid_vectors("texts and data must be lists of the same length"), {}, False
    if not all(isinstance(t, str) for t in texts) or len(set(texts)) != len(texts):
        return _invalid_vectors("texts must be distinct strings"), {}, False
    vectors = {}
    for index, (text, item) in enumerate(zip(texts, data)):
        try:
            raw = base64.b64decode(item, validate=True)
        except (TypeError, ValueError):
            return _invalid_vectors(f"data[{index}] is not base64"), {}, False
        if len(raw) != 4 * LENT_VECTOR_DIM:
            return _invalid_vectors(f"data[{index}] is not {LENT_VECTOR_DIM} float32 values"), {}, False
        vector = list(struct.unpack(f"<{LENT_VECTOR_DIM}f", raw))
        if not all(math.isfinite(x) for x in vector) or not any(vector):
            return _invalid_vectors(f"data[{index}] is not a finite, non-zero vector"), {}, False
        vectors[text] = vector
    if name != model:
        return _df_rejection(
            "model_mismatch", "the vectors were computed by another embedding model than the owner's configuration names",
            "give the server and the owner the same embedding.model in config.json, then retry"), {}, False
    return None, vectors, available


def _load_tool_read_vec(core, conn: sqlite3.Connection, lane: str) -> bool:
    """Load sqlite-vec on a tool-read connection; False (logged) if it cannot be loaded. NOT
    `core._load_vec_extension`: that one turns off the process-wide `_VEC_BACKEND_AVAILABLE` on failure, which would
    also stop this owner mirroring embedding writes."""
    try:
        conn.enable_load_extension(True)
        try:
            core._sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        return True
    except Exception as exc:  # noqa: BLE001 -- a search without the index still answers, and says so
        logging.getLogger("engramd_owner").warning(
            "tool read: sqlite-vec could not be loaded on the %s lane's read connection (%s: %s); searches there run "
            "without the vector index", lane, type(exc).__name__, exc)
        return False


def _with_index_unavailable(result):
    """Add `vector_index: unavailable` to a surface or query body's reply: the search ran without the vector index,
    said with this one token and nothing of the failure. An error reply, or anything else, is returned unchanged."""
    try:
        reply = json.loads(result)
    except (TypeError, ValueError):
        return result
    if not isinstance(reply, dict) or "error" in reply:
        return result
    reply["vector_index"] = "unavailable"
    return json.dumps(reply)


class _ClientReadGate:
    """Holds ONLY the client-read connection. Any future client-facing
    read operation (U4c's read-template registry, U4d's real client
    wiring) dispatches through an object shaped like this one, never
    through EngramdOwner directly -- so it is structurally impossible for
    a client-facing read to reach the owner-internal connection even by
    accident (test 22). Deliberately independent of the authorizer: this
    isolates ROUTING, not the floor (`_client_read_authorizer` above is
    the floor itself; test 7 in the design doc's own numbering, not owned
    by this unit, is what checks the floor can't be bypassed by a
    registry bug)."""

    def __init__(
        self, conn: sqlite3.Connection, registry: "rr.Registry | None" = None, *, home: "Path"
    ) -> None:
        self._conn = conn
        # #3741: the owner's home, handed to `_engram_core(home)` by the typed ops that run
        # engram_core code. Required (keyword-only): a gate without a home is a TypeError.
        self._home = home
        # U4c (#3196): the read-template registry. None means the EMPTY
        # registry -- a gate built without one refuses everything; it never
        # defaults to permissive.
        self._registry = registry if registry is not None else rr.EMPTY_REGISTRY

    def execute(self, sql: str, params: tuple = (), *, deadline: float):
        """Registry lookup FIRST (R1-R3, R8), then the existing deadline
        path. A refused request is RETURNED as an `rr.Rejected` -- never
        raised, and nothing is prepared on the connection (R2). An admitted
        statement runs the deadline path unchanged; its authorizer and
        resource bounds remain the second, independent layer (R9)."""
        refusal = self._registry.check(sql, params)
        if refusal is not None:
            return refusal
        try:
            return self._execute_admitted(sql, params, deadline=deadline)
        except sqlite3.OperationalError as exc:
            # The split is by SQLite's own error code. SQLITE_ERROR (1) is a
            # statement-level error from a bad parameter (e.g. malformed JSON
            # into json_each(?)): the CLIENT's fault, so it is returned. The
            # deadline abort (SQLITE_INTERRUPT, 9) and the resource-limit abort
            # (sqlite3.DataError / SQLITE_TOOBIG, not an OperationalError) are
            # the OWNER's controls and propagate to the dispatcher. No
            # sqlite_errorcode (Python < 3.11): not convertible -- fail loud.
            if getattr(exc, "sqlite_errorcode", None) != 1:
                raise
            logging.getLogger("engramd_owner").warning(
                "admitted read failed at execution (template %s): %s: %s",
                rr.template_key(sql), type(exc).__name__, exc)
            return rr.Rejected(
                reason="read_failed",
                detail=f"{type(exc).__name__}: {exc}"[:200],
                remedy="the statement was admitted but failed at execution; if the parameters "
                "are valid this may be an owner-side fault (schema drift), see the owner log",
            )

    def execute_typed(self, sql: str, params: tuple = (), *, deadline: float) -> list:
        """Entry point for a TYPED owner method's fixed statement (#3665 `df`):
        skips the read-template registry and goes straight to
        `_execute_admitted`. Sound because the registry exists to vet
        CLIENT-SUPPLIED SQL text, and here none can exist: `sql` must be a
        member of the module-level `_TYPED_STATEMENTS` (enforced here, not
        merely documented -- any other string raises ValueError before anything
        is prepared), parameters are bound, and the authorizer floor on this
        connection (the second, independent layer) still applies to everything
        that is prepared. Still holds only the client-read connection, so the
        routing guarantee is unchanged. SQLite errors propagate to the caller's
        `_read_failed` / deadline mapping."""
        if sql not in _TYPED_STATEMENTS:
            raise ValueError(f"execute_typed: not a typed statement: {sql[:60]}")
        return self._execute_admitted(sql, params, deadline=deadline)

    def run_chain(self, node_id: str, max_depth: int, *, deadline: float) -> dict:
        """Entry point for the typed `chain` method (#3740): run
        `engram_core.generalization_chain(<this connection>, node_id, max_depth)` with the
        request deadline armed, and return its dict. It is NOT `execute_typed` and does NOT
        touch `_TYPED_STATEMENTS`: the walk's statements are fixed code inside engram_core,
        not text from the client, so there is no statement string for the gate to vet, and
        the set stays exactly `df`'s two. What still holds: this gate has only the
        client-read connection (routing), the permanent authorizer floor applies to every
        statement the walk prepares (a denied one surfaces as a SQLite error), and the
        progress handler stops the walk at `deadline`, exactly as `_execute_admitted` does.
        The caller has already validated and clamped `node_id` / `max_depth`. SQLite errors
        and ImportError propagate to the caller's mapping.

        Why one deadline covers the whole walk: the progress handler's VM-step counter
        accumulates across the walk's ~9 REUSED cached statements (the connection's statement
        cache keeps them across the walk's hops), so the handler fires on the walk's total work,
        not once per statement. A future change that builds per-call SQL text in engram_core
        (new text per hop, a cache miss each time) would weaken that, and the deadline with it;
        re-measure before making such a change.

        What the deadline does NOT reach: the final `cycle_detected` DFS inside
        `generalization_chain` issues zero SQL, so the progress handler cannot fire in it, by
        construction. Its cost is O(V+E) of the reached subgraph (about 40k dict operations at
        20k fan-in, sub-millisecond). A future change that moves work into that DFS would void
        the deadline guarantee silently; re-measure before making one.

        `engram_core.generalization_chain` itself refuses a negative or non-int depth (ValueError);
        the owner op's own named refusal (`chain_max_depth_negative` / `chain_max_depth_not_int`)
        runs first, so that error is never reached from a client request."""
        core = _engram_core(self._home)
        _arm_read_deadline(self._conn, deadline)
        try:
            return core.generalization_chain(self._conn, node_id, max_depth)
        finally:
            # same slate-clearing as _execute_admitted: no stale deadline for the next call
            self._conn.set_progress_handler(None, 0)

    def run_confidence_by_type(self, modes: list, *, deadline: float) -> dict:
        """Entry point for the typed `confidence_by_type` method (#3741): the by_type confidence
        distribution for each mode, computed by `engram_stats.confidence_by_type` (the SAME code
        `engram_stats` runs, so the two are equal by construction) on THIS client-read connection
        with the request deadline armed, plus the owner home's `current_turn`. Returns
        `{"current_turn": int, "by_mode": {mode: {"by_type": ...}}}`.

        Like `run_chain` it is NOT `execute_typed` and `_TYPED_STATEMENTS` is not widened: the
        statements are fixed code in engram_stats, the client sends only mode NAMES (already
        validated by `_cbt_param_refusal`), and the authorizer floor on this connection applies to
        everything prepared. Read-only: no write, no tool_timing, no migration, no `_get_db`.
        SQLite errors and ImportError propagate to the caller's mapping."""
        core = _engram_core(self._home)
        import engram_stats  # after _engram_core(home): the core must be pointed at the home first

        _arm_read_deadline(self._conn, deadline)
        try:
            by_mode = engram_stats.confidence_by_type(self._conn, modes, engram_stats._now_utc())
            return {"current_turn": int(core._get_current_turn()), "by_mode": by_mode}
        finally:
            self._conn.set_progress_handler(None, 0)

    def run_user_version(self, *, deadline: float) -> object:
        """Entry point for the typed `user_version` method (#2652 row 43): ONE `PRAGMA user_version` on THIS
        client-read connection with the request deadline armed. Returns the one cell of the one row, unchecked
        (the caller refuses anything that is not an int).

        Like `run_chain` it is NOT `execute_typed` and `_TYPED_STATEMENTS` is not widened: the statement is a
        fixed literal here, the client sends no parameter, and the authorizer floor on this connection (the
        read form of `PRAGMA user_version` is on `CLIENT_READ_PRAGMA_ALLOWLIST`; the write form stays denied)
        still applies to what is prepared. SQLite errors propagate to the caller's mapping."""
        _arm_read_deadline(self._conn, deadline)
        try:
            rows = self._conn.execute("PRAGMA user_version").fetchall()
        finally:
            self._conn.set_progress_handler(None, 0)
        if len(rows) != 1 or len(rows[0]) != 1:
            raise sqlite3.DataError("PRAGMA user_version did not answer one single-column row")
        return rows[0][0]

    def run_store_class(self, *, deadline: float) -> dict:
        """Entry point for the typed `store_class` method (#5098, ledger row 84): the two facts the config-missing
        refusal classifies a store by, read on THIS client-read connection with the request deadline armed, and
        nothing else: whether a `nodes` table exists, and how many `type='axiom'` rows it holds.

        A store with no `nodes` table answers `nodes_table` False and `axiom_count` 0 without raising (that absence
        is the answer, not an error). Like `run_user_version` it is NOT `execute_typed`: both statements are fixed
        literals here, the client sends no parameter, and the authorizer floor still applies to what is prepared
        (`sqlite_master` and `nodes` are plain READs). SQLite errors propagate to the caller's mapping."""
        _arm_read_deadline(self._conn, deadline)
        try:
            tables = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='nodes'").fetchall()
            if not tables:
                return {"nodes_table": False, "axiom_count": 0}
            rows = self._conn.execute("SELECT COUNT(*) FROM nodes WHERE type='axiom'").fetchall()
        finally:
            self._conn.set_progress_handler(None, 0)
        if len(rows) != 1 or len(rows[0]) != 1:
            raise sqlite3.DataError("COUNT(*) did not answer one single-column row")
        return {"nodes_table": True, "axiom_count": rows[0][0]}

    def _execute_admitted(self, sql: str, params: tuple, *, deadline: float) -> list:
        """The deadline-armed execute path, reached only for a statement the
        registry admitted. Reached from `EngramdOwner._handle_read()` (the
        client-facing `read` method, U4d #3197) via `execute()`."""
        _arm_read_deadline(self._conn, deadline)
        try:
            return self._conn.execute(sql, params).fetchall()
        finally:
            # Progress handlers persist on the connection until replaced
            # or cleared -- clear it so a later call (with its own,
            # different deadline) always starts from a clean slate rather
            # than silently inheriting a deadline that has already
            # passed.
            self._conn.set_progress_handler(None, 0)


def _darwin_unsupported_reason() -> str | None:
    """The Darwin branch of `platform_unsupported_reason()` (#3666, design doc
    §2.5): None only when all three prerequisites hold; otherwise a refusal
    naming the FIRST missing one. Each is read from its own primitive (the
    `socket` attribute, the two module path constants) so a test can remove
    exactly one -- never by patching `platform.system` alone (#3375)."""
    if not hasattr(socket, "LOCAL_PEERCRED"):
        return (
            "refusing to start: this Python/OS build has no "
            "socket.LOCAL_PEERCRED -- the Darwin peer-credential check "
            "(design doc §2.2) cannot run here, and starting without it "
            "would be a silent permission-layer gap"
        )
    if not os.path.exists(DARWIN_CHMOD):
        return (
            f"refusing to start: {DARWIN_CHMOD} is required to strip "
            f"inherited ACLs on the socket's run/ directory (`chmod -N`, "
            f"design doc §2.1) and was not found; it is called by absolute "
            f"path, never through PATH"
        )
    if not os.path.isdir(DARWIN_DEV_FD):
        return (
            f"refusing to start: {DARWIN_DEV_FD} is not a directory -- the "
            f"run/ strip and its ACL read-back address the open directory fd "
            f"as {DARWIN_DEV_FD}/<fd> (design doc §2.5)"
        )
    return None


def _darwin_acl_entries_via_fd(fd: int) -> list[str]:
    """The ACL entries on the object behind `fd`, read THROUGH that fd with
    libc's `acl_get_fd_np` (#3666, design doc §2.5's open read-back item).
    Returns one text line per entry; `[]` means no ACL.

    Measured on macOS 26.6.2: with no ACL, `acl_get_fd_np` returns NULL with
    errno ENOENT (that is the documented "no ACL", not a failure); with an
    entry it returns the acl_t, whose `acl_to_text` lists it. (`ls -led
    /dev/fd/<fd>` was tried first and shows NO entry for a directory that
    carries one, so it cannot serve as the read-back.) Any other failure, or a
    libc without these symbols, raises OwnerAclNotStripped: an ACL we
    could not read is not an ACL we may call absent."""
    import ctypes  # lazy: Darwin-only, keeps the Linux import path untouched

    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        get_fd = libc.acl_get_fd_np
        get_fd.restype = ctypes.c_void_p
        get_fd.argtypes = [ctypes.c_int, ctypes.c_int]
        to_text = libc.acl_to_text
        to_text.restype = ctypes.c_void_p
        to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
        free = libc.acl_free
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_int
    except (OSError, AttributeError) as exc:
        raise OwnerAclNotStripped(
            f"refusing to start: cannot read back the ACL on run/ (libc "
            f"acl_get_fd_np unavailable: {exc}); an unverified strip is not "
            f"accepted"
        ) from exc

    ACL_TYPE_EXTENDED = 0x00000100  # <sys/acl.h>
    ctypes.set_errno(0)
    acl = get_fd(fd, ACL_TYPE_EXTENDED)
    if not acl:
        err = ctypes.get_errno()
        if err == errno.ENOENT:
            return []
        raise OwnerAclNotStripped(
            f"refusing to start: ACL read-back on run/ failed "
            f"(acl_get_fd_np errno {err}: {os.strerror(err)}); an unverified "
            f"strip is not accepted"
        )
    try:
        length = ctypes.c_ssize_t()
        text_ptr = to_text(acl, ctypes.byref(length))
        if not text_ptr:
            err = ctypes.get_errno()
            raise OwnerAclNotStripped(
                f"refusing to start: ACL read-back on run/ found an ACL it "
                f"could not render (acl_to_text errno {err}: "
                f"{os.strerror(err)}); an unverified strip is not accepted"
            )
        try:
            text = ctypes.string_at(text_ptr).decode("utf-8", "replace")
        finally:
            free(text_ptr)
    finally:
        free(acl)
    # "!#acl 1" header, then one "kind:guid:name:id:allow|deny:perms" per entry.
    return [ln for ln in text.splitlines() if ln and not ln.startswith("!#acl")]


def _owner_arm() -> str | None:
    """Which permission arm this seat runs (#3708): "linux", "darwin", or None
    for any other platform. The decision now lives in the client, as
    `ec.platform_arm()` (#3712), keyed on `platform.system()` ALONE: the client
    also needs the platform (its socket-path limit) and must never import the
    owner, so the one source sits on the side of the import direction both can
    reach. This stays a name here because the platform gate, the TCC check,
    `_harden_run_dir` and the peer check all ask it, and tests patch it. The
    `hasattr(socket, ...)` prerequisite checks do not choose an arm; they ask
    whether the chosen arm's tool exists."""
    return ec.platform_arm()


def platform_unsupported_reason() -> str | None:
    """Why this seat cannot run the owner, or None when it can (#3194, #3292).

    Linux: three checks, in this order, first failure wins: (1) not Linux,
    (2) no `os.getxattr` or no `os.removexattr` (the strip and its read-back
    are xattr calls on the run/ fd, #4929; no `setfacl`/`getfacl` binary is
    needed), (3) no `socket.SO_PEERCRED`.
    Darwin (#3666): `_darwin_unsupported_reason()` -- `socket.LOCAL_PEERCRED`,
    `/bin/chmod` and `/dev/fd`, each named when missing. Any other platform
    refuses.
    `EngramdOwner._check_platform_support()` raises `OwnerPermissionUnsupported`
    with the returned string, and the test suite's `requires_linux_owner`
    marker skips on `is not None`, so the refusal and the skip share this one
    definition."""
    arm = _owner_arm()
    if arm == "darwin":
        return _darwin_unsupported_reason()
    if arm != "linux":
        return (
            f"refusing to start: the socket permission layer (ACL "
            f"strip on run/, SO_PEERCRED peer check) is only "
            f"implemented for Linux and Darwin in this build; this seat "
            f"reports platform.system() == {platform.system()!r}"
        )
    missing_xattr = [n for n in ("getxattr", "removexattr") if not hasattr(os, n)]
    if missing_xattr:
        return (
            f"refusing to start: this Python/OS build has no "
            f"{' or '.join('os.' + n for n in missing_xattr)} -- the ACL "
            f"strip on the socket's run/ directory (design doc §2.1) and "
            f"its read-back (§2.2: an unverified strip is a silent gap) "
            f"cannot run here"
        )
    if not hasattr(socket, "SO_PEERCRED"):
        return (
            "refusing to start: this Python/OS build has no "
            "socket.SO_PEERCRED -- the peer-credential check (design "
            "doc §2.2) cannot run here, and starting without it would "
            "be a silent permission-layer gap"
        )
    return None


_ACL_LEFTOVER_LIST_MAX = 10
_ACL_BASE_RE = re.compile(r"^(user|group|other)::\S*(\s+#.*)?$")

# The two xattrs that carry a directory's POSIX ACL (#4929). The access ACL holds
# the named entries and the mask; the default ACL is what new children inherit.
_ACL_XATTR_ACCESS = "system.posix_acl_access"
_ACL_XATTR_DEFAULT = "system.posix_acl_default"
_ACL_XATTR_NAMES = (_ACL_XATTR_ACCESS, _ACL_XATTR_DEFAULT)
# "No ACL here": ENODATA = nothing set; ENOTSUP = this filesystem has no ACLs, so
# nothing can be set (EOPNOTSUPP is a different number on some kernels).
_ACL_NOTSUP_ERRNOS = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP})
_ACL_ABSENT_ERRNOS = frozenset({errno.ENODATA}) | _ACL_NOTSUP_ERRNOS
# Non-POSIX ACL xattrs this owner cannot judge (#4933), read before the POSIX names,
# in this order, with the kind its refusal names (article included, so the text
# reads "an NFSv4 ACL" / "a CIFS/SMB ACL"). Any value at all refuses.
_ACL_XATTR_UNJUDGED = (
    ("system.nfs4_acl", "an NFSv4 ACL"),
    ("system.nfs4_dacl", "an NFSv4 ACL"),
    ("system.nfs4_sacl", "an NFSv4 ACL"),
    ("system.cifs_acl", "a CIFS/SMB ACL"),
)
_ACL_XATTR_VERSION = 2
_ACL_XATTR_ENTRY = struct.Struct("<HHI")
_ACL_XATTR_TAGS = {1: "user", 2: "user", 4: "group", 8: "group", 16: "mask", 32: "other"}
_ACL_XATTR_NAMED_TAGS = frozenset({2, 8})


def _errno_name(exc: OSError) -> str:
    if exc.errno is None:
        return "unknown errno"
    return errno.errorcode.get(exc.errno, str(exc.errno))


def _perm_text(bits: int) -> str:
    return ("r" if bits & 4 else "-") + ("w" if bits & 2 else "-") + ("x" if bits & 1 else "-")


def _decode_posix_acl_xattr(blob: bytes, default: bool = False, where: str | None = None) -> list[str]:
    """Decode a `system.posix_acl_{access,default}` xattr value into getfacl-style
    entry strings (#4929): `user::rwx`, `user:<uid>:rwx`, `group::r-x`,
    `group:<gid>:r-x`, `mask::rwx`, `other::---`, each prefixed `default:` when
    `default` is set. Format: a little-endian u32 version (must be 2), then N
    8-byte entries `<HHI` = (tag, perm, id); tags 1 user_obj, 2 user, 4 group_obj,
    8 group, 16 mask, 32 other; perm bits 4=r 2=w 1=x; id is meaningful for tags 2
    and 8 only. A blob that does not parse (short, wrong version, a length that is
    not 4 + 8k, an unknown tag) raises OwnerAclNotStripped: an ACL that cannot be
    read cannot be called stripped. Never struct.error / IndexError, never a
    silent skip."""
    where = where if where is not None else "the run/ directory"
    prefix = "default:" if default else ""
    xname = _ACL_XATTR_DEFAULT if default else _ACL_XATTR_ACCESS

    def refuse(reason: str) -> "OwnerAclNotStripped":
        return OwnerAclNotStripped(
            f"refusing to start: the {xname} value on {where} is malformed "
            f"({reason}) -- the ACL strip could not be verified"
        )

    if not isinstance(blob, (bytes, bytearray)):
        raise refuse(f"expected bytes, got {type(blob).__name__}")
    if len(blob) < 4:
        raise refuse(f"{len(blob)} bytes is shorter than the 4-byte version header")
    (version,) = struct.unpack_from("<I", blob, 0)
    if version != _ACL_XATTR_VERSION:
        raise refuse(f"version {version}, expected {_ACL_XATTR_VERSION}")
    if (len(blob) - 4) % _ACL_XATTR_ENTRY.size:
        raise refuse(f"length {len(blob)} is not 4 + {_ACL_XATTR_ENTRY.size}k")
    entries: list[str] = []
    for off in range(4, len(blob), _ACL_XATTR_ENTRY.size):
        tag, perm, ident = _ACL_XATTR_ENTRY.unpack_from(blob, off)
        kind = _ACL_XATTR_TAGS.get(tag)
        if kind is None:
            raise refuse(f"unknown entry tag {tag}")
        qualifier = str(ident) if tag in _ACL_XATTR_NAMED_TAGS else ""
        entries.append(f"{prefix}{kind}:{qualifier}:{_perm_text(perm)}")
    return entries


def _read_acl_entries(fd: int, run_dir=None, *, notsup: "list[str] | None" = None) -> list[str]:
    """The ACL entries of the directory open as `fd`, one getfacl-style string
    per entry (#3698, #4929). Reads `os.getxattr(fd, name)` for
    `system.posix_acl_access` and `system.posix_acl_default` through the SAME fd
    the strip used -- never a path, so a swap of run/ between strip and read-back
    cannot report a clean ACL for a different directory. ENODATA or ENOTSUP for a
    name means that ACL is absent; any other OSError raises OwnerAclNotStripped
    ("could not be verified"): an unverifiable strip refuses. A present blob is
    decoded by `_decode_posix_acl_xattr` (a blob that does not decode refuses the
    same way), and `_acl_leftovers` remains the one judge. When the ACCESS ACL is
    absent the base triple comes from the mode bits (`os.fstat(fd).st_mode`), as
    getfacl printed it, so the judge always sees a base triple. `notsup`, if
    given, receives the names that answered ENOTSUP (the caller logs the
    no-ACL-filesystem branch from it).

    Non-POSIX ACLs (#4933): before the POSIX names, the same fd is read for
    `system.nfs4_acl`, `system.nfs4_dacl`, `system.nfs4_sacl` and
    `system.cifs_acl`, in that order, whatever the POSIX names answer. Any value
    (an empty one included) raises OwnerAclNotStripped: this owner cannot judge
    an NFSv4 or CIFS/SMB ACL, so it cannot verify that no entry widens access to
    its socket -- the refusal says "cannot judge", not "insecure". ENODATA,
    ENOTSUP or EOPNOTSUPP means absent (and never enters `notsup`); any other
    OSError refuses as "could not be verified". Bound: a filesystem that keeps
    its ACLs under some other xattr name is not covered by this read."""
    where = str(run_dir) if run_dir is not None else f"fd {fd}"
    for name, kind in _ACL_XATTR_UNJUDGED:
        try:
            os.getxattr(fd, name)
        except OSError as exc:
            if exc.errno in _ACL_ABSENT_ERRNOS:
                continue
            raise OwnerAclNotStripped(
                f"refusing to start: `os.getxattr` of {name} on {where} (via "
                f"its open fd) failed with {_errno_name(exc)} ({exc.strerror}) "
                f"-- the ACL strip could not be verified"
            ) from exc
        raise OwnerAclNotStripped(
            f"refusing to start: {where} carries {kind} ({name}); this owner "
            f"cannot judge {kind}, so it cannot verify that no ACL entry widens "
            f"access to its socket -- move ENGRAM_HOME to a local filesystem "
            f"(POSIX ACLs or none)"
        )
    entries: list[str] = []
    access_present = False
    for name in _ACL_XATTR_NAMES:
        is_default = name == _ACL_XATTR_DEFAULT
        try:
            blob = os.getxattr(fd, name)
        except OSError as exc:
            if exc.errno in _ACL_ABSENT_ERRNOS:
                if notsup is not None and exc.errno in _ACL_NOTSUP_ERRNOS:
                    notsup.append(name)
                continue
            raise OwnerAclNotStripped(
                f"refusing to start: `os.getxattr` of {name} on {where} (via "
                f"its open fd) failed with {_errno_name(exc)} ({exc.strerror}) "
                f"-- the ACL strip could not be verified"
            ) from exc
        entries.extend(_decode_posix_acl_xattr(blob, default=is_default, where=where))
        if not is_default:
            access_present = True
    if not access_present:
        try:
            mode = os.fstat(fd).st_mode
        except OSError as exc:
            raise OwnerAclNotStripped(
                f"refusing to start: the mode of {where} could not be read "
                f"({exc}) -- the ACL strip could not be verified"
            ) from exc
        base = [
            f"user::{_perm_text(mode >> 6)}",
            f"group::{_perm_text(mode >> 3)}",
            f"other::{_perm_text(mode)}",
        ]
        entries = base + entries
    return entries


def _acl_leftovers(entries: list[str]) -> list[str]:
    """The entries that make a stripped ACL NOT clean (#3698): everything but
    exactly one each of user::, group::, other:: (any permission bits). A
    named entry, mask::, any default: line or an unrecognised line is listed
    verbatim; a missing or duplicated base entry is listed as a note."""
    leftovers: list[str] = []
    seen: dict[str, int] = {"user": 0, "group": 0, "other": 0}
    for ln in entries:
        m = _ACL_BASE_RE.match(ln)
        if m is None:
            leftovers.append(ln)
        else:
            seen[m.group(1)] += 1
            if seen[m.group(1)] > 1:
                leftovers.append(ln)
    for kind, n in seen.items():
        if n == 0:
            leftovers.append(f"<missing base entry {kind}::>")
    return leftovers


# ---------------------------------------------------------------------------
# The owner's first write: the typed `use_reward` op (#3822, U11 of #2652, Stage A)
# ---------------------------------------------------------------------------
#
# docs/internal/2652-engrammanager-design.md SS3.1 (typed writes, never a generic write_sql) and SS5.4
# (read-back acknowledgement + idempotency key). The client supplies ONLY {node_ids, action,
# request_id}: no alpha, no config path, no value. alpha is owner-side
# (`engram_restamp.USE_ALPHA[action]`); the memory config is the OWNER'S OWN
# `ENGRAM_HOME/config.json`, read fresh on every call.

# Every method in the table carries a kind. The write kinds are a DECLARED, CLOSED set: one constant, pinned
# by tests/test_engramd_use_reward_3822.py to exactly the four below. An unclassified method is
# default-deny at dispatch.
METHOD_KINDS = frozenset({"read", "write"})
# the 2nd write: #3856; the 3rd and 4th: #3879 (the regenerate-embeddings tool's `fill_embeddings` / `finish_embedding_regen`);
# the 5th and 6th: #4421 (the unblock run's `cascade_unblock_start` / `cascade_unblock_end`: they write the run FILE, not the store);
# the 7th: #4651 part A (`publish_prepared_embeddings`: already-encoded vectors through the shared strict primitive)
PUBLISH_PREPARED_EMBEDDINGS = "publish_prepared_embeddings"
# the 8th: S-2 PR2 (#2652; `ensure_setup`: the owner re-runs the store's one-time setup on its own connection)
WRITE_METHODS = frozenset({"use_reward", "advance_moment_cursor", "fill_embeddings", "finish_embedding_regen",
                           "cascade_unblock_start", "cascade_unblock_end", PUBLISH_PREPARED_EMBEDDINGS, "ensure_setup"})
# #5437: and one write per in-place-update or edge tool, named for the tool. Each takes exactly {payload_json,
# request_id}; `_handle_tool_write` serves all of them. #5449: the six focus tools are served the same way.
WRITE_METHODS = WRITE_METHODS | lg.TOOL_WRITE_OPS | lg.FOCUS_WRITE_OPS
# S-4.3 (#2652): the node-creating tools, served by the same handler, with one more parameter (`embedding`).
WRITE_METHODS = WRITE_METHODS | lg.CREATE_WRITE_OPS
# Writes whose handler also receives the WIRE envelope's `request_id` (as a third argument): their params are a
# closed key set that cannot carry one (`fill_embeddings`: exactly {model, items}). use_reward carries its own
# request_id inside params and is not in this set.
WIRE_REQUEST_ID_METHODS = frozenset({"fill_embeddings", "cascade_unblock_start", "cascade_unblock_end",
                                     PUBLISH_PREPARED_EMBEDDINGS})

# The closed action enum (today one action). Anything else is refused before the store is touched.
USE_REWARD_ACTIONS = frozenset({"mention"})
USE_REWARD_MAX_IDS = 500  # per call; enforced before any SQL (an over-cap call opens no transaction)
USE_REWARD_NODE_ID_MAX_BYTES = 256
USE_REWARD_REQUEST_ID_MAX_BYTES = 128  # a uuid4 string is 36
# The TOTAL time one use_reward may spend WAITING (seconds): the `_owner_lock` acquire PLUS SQLite's busy wait
# for a competing direct writer share this one budget (the busy timeout for the op is the REMAINING budget).
# When it runs out the op answers the typed, DETERMINATE `busy` with nothing committed. It is pinned by a test to
# be strictly less than `engramd_client.OWNER_WRITE_CLIENT_TIMEOUT - OWNER_WRITE_REPLY_RESERVE`, so that answer
# arrives before the client gives up. Read at call time.
OWNER_WRITE_LOCK_WAIT = 1.0
USE_REWARD_MONOTONE_FLOOR = 0.99  # ids at or above this utility are exempt from the monotone read-back invariant
USE_REWARD_BUSY_RETRY_SLEEP = 0.02  # seconds between attempts while a direct writer holds the store's write lock

# The triggers on `nodes` in the real schema, MEASURED (9), pinned against sqlite_master by a test: a newly
# added trigger fails that cell loudly. None of them fires on UPDATE of utility_score / importance_score /
# recall_turn (each is AFTER INSERT / AFTER DELETE / BEFORE UPDATE OF metadata / AFTER UPDATE OF status,
# is_current, claim-and-text columns), so the set whose statements the op admits BY NAME is empty.
USE_REWARD_NODES_TRIGGERS_PINNED = frozenset({
    "nodes_fts_insert", "nodes_fts_delete", "nodes_retract_remove_from_fts", "nodes_fts_supersede_remove",
    "nodes_fts_rewrite_resync", "nodes_metadata_json_guard_insert", "nodes_metadata_json_guard_update",
    "nodes_text_nul_guard_insert", "nodes_text_nul_guard_update",  # #3765
})
USE_REWARD_ADMITTED_TRIGGERS: frozenset = frozenset()

# Column-exact allowlist, MEASURED from one real use_reward on the real schema (the recording authorizer's
# tuples are pinned in the test): reads of nodes.id / utility_score / importance_base / recall_count by the
# shared function, plus importance_score / recall_turn by the read-back; updates of exactly the three columns.
USE_REWARD_READ_COLUMNS = frozenset({
    "id", "utility_score", "importance_base", "recall_count", "importance_score", "recall_turn",
})
USE_REWARD_UPDATE_COLUMNS = frozenset({"utility_score", "importance_score", "recall_turn"})
USE_REWARD_SAVEPOINT = "engram_use_restamp"  # the shared function's own SAVEPOINT name


def _use_reward_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The op-scoped allowlist (pure): True iff this authorizer call is one use_reward needs. Everything else
    (INSERT, DELETE, other columns / tables / attached dbs, PRAGMA, DDL, functions, other savepoints) is False.
    A statement originating in a trigger or view is admitted only if that trigger is NAMED in
    USE_REWARD_ADMITTED_TRIGGERS (empty today: none fires), and is then held to the same column rules."""
    if trigger_or_view is not None and trigger_or_view not in USE_REWARD_ADMITTED_TRIGGERS:
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    if action_code == sqlite3.SQLITE_READ:
        return db_name == "main" and arg1 == "nodes" and arg2 in USE_REWARD_READ_COLUMNS
    if action_code == sqlite3.SQLITE_UPDATE:
        return db_name == "main" and arg1 == "nodes" and arg2 in USE_REWARD_UPDATE_COLUMNS
    if action_code == sqlite3.SQLITE_TRANSACTION:
        return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
    if action_code == sqlite3.SQLITE_SAVEPOINT:
        return arg1 in ("BEGIN", "RELEASE", "ROLLBACK") and arg2 == USE_REWARD_SAVEPOINT
    return False


# --- the tool writes (#5437): which rows each body may change ------------------------------------------------
# Per tool, the (verb, table, column) shapes its body writes; reads are open (the bodies read what they like).
# ("savepoint", name) admits that one named savepoint. Nothing else is admitted: no PRAGMA, DDL or ATTACH.
_NODE_METADATA = (("update", "nodes", "metadata"),)
_AUDIT = (("insert", "edit_history", None),)
_ADD_EDGE = (("insert", "edges", None),)
_EXEMPLAR = _ADD_EDGE + _AUDIT + _NODE_METADATA + (
    ("update", "nodes", "utility_score"), ("update", "nodes", "importance_score"), ("update", "nodes", "recall_turn"),
    ("savepoint", USE_REWARD_SAVEPOINT, None))
_SET_ACTIVE = (("update", "focus_state", "active_set_name"),)
_FOCUS_NODES = (("update", "nodes", "focused_at"), ("update", "nodes", "focus_reason"))
_CREDIT = (("update", "nodes", "utility_score"),)
_RESTAMP = (("update", "nodes", "importance_score"), ("update", "nodes", "recall_turn"),
            ("savepoint", USE_REWARD_SAVEPOINT, None))
_SAVE_SET = (("insert", "focus_sets", None), ("update", "focus_sets", "node_ids"),
             ("update", "focus_sets", "description"), ("update", "focus_sets", "created_at"))
_COUNT_LOAD = (("update", "focus_sets", "last_loaded_at"), ("update", "focus_sets", "load_count"))
_FOCUS = _FOCUS_NODES + _AUDIT + _SET_ACTIVE + _CREDIT
# What a creating body writes: the node and its edges, the id sequence, the audit row, the vector, the restore flag
# and the reward. The vec mirror and the text index are not here: see CREATE_INDEX_WRITES.
_NEW_NODE = (
    ("insert", "nodes", None), ("insert", "edges", None), ("insert", "edit_history", None),
    ("insert", "sequences", None), ("update", "sequences", "last_num"),
    ("update", "nodes", "importance_base"), ("update", "nodes", "importance_score"), ("update", "nodes", "recall_turn"),
    ("update", "nodes", "embedding"), ("update", "nodes", "utility_score"),
    ("insert", "embedding_restore_state", None), ("update", "embedding_restore_state", "not_fully_restored"),
    ("update", "embedding_restore_state", "null_count"), ("update", "embedding_restore_state", "cause"),
    ("update", "embedding_restore_state", "updated_at"), ("savepoint", USE_REWARD_SAVEPOINT, None))
# A create that cites nothing for reward: no utility update and no reward savepoint.
_NEW_NODE_NO_REWARD = tuple(
    shape for shape in _NEW_NODE
    if shape not in (("update", "nodes", "utility_score"), ("savepoint", USE_REWARD_SAVEPOINT, None)))
#: The savepoint the vector refresh of the recall-summaries op opens, in the one primitive.
SUMMARIES_SAVEPOINT = "recall_summary_vector_refresh"
TOOL_WRITE_ALLOWS = {
    # Its writes are in SUMMARIES_WRITES, which names the trigger of each; only the savepoint is a shape here.
    lg.SUMMARIES_WRITE_OP: (("savepoint", SUMMARIES_SAVEPOINT, None),),
    "engram_ask": _NEW_NODE,
    "engram_add_conjecture": _NEW_NODE,
    "engram_contradict": _NEW_NODE,
    "engram_add_axiom": _NEW_NODE,
    "engram_add_definition": _NEW_NODE,
    "engram_add_goal": _NEW_NODE,
    "engram_derive": _NEW_NODE,
    "engram_add_person": _NEW_NODE,
    "engram_add_cornerstone": _NEW_NODE,
    "engram_add_task": _NEW_NODE + _NODE_METADATA,  # the parent's metadata gets its scope
    "engram_goal_tension": _NEW_NODE_NO_REWARD,
    "engram_add_trust_signal": _NEW_NODE_NO_REWARD,
    "engram_report_feeling": _NEW_NODE_NO_REWARD,
    "engram_add_observation": _NEW_NODE_NO_REWARD + _NODE_METADATA,  # the evidence row's metadata gets its scope
    "engram_add_lesson": _NEW_NODE_NO_REWARD,
    "engram_focus": _FOCUS + _RESTAMP,
    "engram_unfocus": _FOCUS,
    "engram_focus_save": _SAVE_SET + _SET_ACTIVE,
    "engram_focus_load": _FOCUS + _RESTAMP + _COUNT_LOAD,
    "engram_focus_swap": _FOCUS + _RESTAMP + _SAVE_SET + _COUNT_LOAD,
    "engram_focus_delete_set": (("delete", "focus_sets", None),) + _SET_ACTIVE,
    "engram_update_task": _NODE_METADATA + _AUDIT + (
        ("update", "nodes", "status"), ("update", "nodes", "importance_base"), ("update", "nodes", "importance_score")),
    "engram_update_lesson": _NODE_METADATA + _AUDIT,
    "engram_update_person": _NODE_METADATA + _AUDIT,
    "engram_set_trust_tier": _AUDIT + (("update", "nodes", "trust_tier"),),
    "engram_set_person_lineage": _NODE_METADATA,
    "engram_add_special_moment": _NODE_METADATA + _AUDIT,
    "engram_activate_goal": _NODE_METADATA,
    "engram_deactivate_goal": _NODE_METADATA,
    "engram_link_about": _ADD_EDGE,
    "engram_add_edge": _ADD_EDGE + _AUDIT,
    "engram_remove_edge": _AUDIT + (("delete", "edges", None),),
    "engram_retype_edge": _AUDIT + (("update", "edges", "relation"), ("update", "nodes", "confidence")),
    "engram_lesson_register_incident": _EXEMPLAR,
    "engram_register_exemplar": _EXEMPLAR,
}


#: What a create's own statements write in the text index and the vector mirror, as (verb, table, column, trigger).
#: MEASURED on the owner path, never a table family by name (`nodes_fts_config` and `nodes_fts_vocab` are read only): a
#: new node's rows; the `DELETE` pair on the text index is FTS5 merging its segments (from the sixteenth small one of a
#: level); the chunk pair opens a vec0 chunk (the first vector, then every 1024th; no new table). A create only ever
#: inserts into the mirror: a new id has no row there, so it never prepares an UPDATE, and neither an UPDATE nor a
#: delete on a vector table is here. A mirror row already stored under the new id (a new node should never have one; a
#: store edited from outside can) makes the mirror step prepare the UPDATE, which is denied, and the create is refused.
#: Admitting the UPDATE would let a create overwrite any node's vector. The authorizer cannot tell FTS5's or vec0's own
#: statement from the same statement written by a body, so these tables also need `_set_shadow_table_guard`.
#: tests/test_s43_ask_owner_5473.py reddens if a SQLite or sqlite-vec build writes another set; re-measure there before
#: widening this.
CREATE_INDEX_WRITES = frozenset(
    {("insert", "nodes_fts", None, "nodes_fts_insert"),
     ("insert", "nodes_fts_data", None, None), ("insert", "nodes_fts_idx", None, None),
     ("insert", "nodes_fts_docsize", None, None),
     ("delete", "nodes_fts_data", None, None), ("delete", "nodes_fts_idx", None, None),
     ("insert", "vec_nodes", None, None), ("insert", "vec_nodes_rowids", None, None),
     ("insert", "vec_nodes_chunks", None, None), ("insert", "vec_nodes_vector_chunks00", None, None),
     ("update", "vec_nodes_rowids", "chunk_id", None), ("update", "vec_nodes_rowids", "chunk_offset", None)})


def _set_shadow_table_guard(conn: sqlite3.Connection, on: bool) -> "bool | None":
    """Set SQLite's defensive mode on `conn` and give the value it had; None where this Python cannot (before
    3.12). With it on, a statement that names a shadow table (`nodes_fts_data`, `vec_nodes_rowids`, ...) is
    refused, while the writes FTS5 and vec0 make themselves go through. sqlite-vec does not declare
    `vec_nodes_vector_chunks00` as a shadow table, so for that one only the authorizer applies."""
    if not hasattr(conn, "setconfig"):
        return None
    before = conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, on)
    return before


#: What the recall-summaries op writes, as (verb, table, column, trigger), MEASURED on the owner path with a recording
#: authorizer on the real schema, never a table family by name and never copied from a create: the node's own columns
#: (the summary, the keywords, the two "needs work" marks, the vector and the metadata with the node's refresh mark);
#: the text index, which the summary UPDATE rewrites through the `nodes_fts_rewrite_resync` trigger (the shadow-table
#: writes carry no trigger, and the DELETE rows are FTS5 merging its segments); and the vector mirror, where a stored
#: row's vector is updated in place and a missing row is inserted (the chunk rows when a new chunk opens). No delete on
#: any vector table. The authorizer cannot tell FTS5's or vec0's own statement from the same statement written by a
#: body, so these tables also need `_set_shadow_table_guard`. tests/test_s43_summaries_owner_5473.py re-measures this
#: over a mirror row present, absent, at a chunk border and for an entry left pending, and reddens if a SQLite or
#: sqlite-vec build writes another set; re-measure there before widening it.
SUMMARIES_WRITES = frozenset(
    {("update", "nodes", column, None)
     for column in ("recall_summary", "recall_keywords", "needs_tightening", "summary_missing", "embedding",
                    "metadata")}
    | {("insert", "nodes_fts", None, "nodes_fts_rewrite_resync")}
    | {(verb, table, None, None) for verb in ("insert", "delete")
       for table in ("nodes_fts_data", "nodes_fts_idx", "nodes_fts_docsize")}
    | {("update", "vec_nodes", "embedding", None)}
    | {("insert", table, None, None)
       for table in ("vec_nodes", "vec_nodes_rowids", "vec_nodes_chunks", "vec_nodes_vector_chunks00")}
    | {("update", "vec_nodes_rowids", column, None) for column in ("chunk_id", "chunk_offset")})


def _tool_write_allows(tool: str):
    """The op-scoped allowlist of one tool write (pure)."""
    shapes = frozenset(TOOL_WRITE_ALLOWS[tool])
    verbs = {sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_DELETE: "delete", sqlite3.SQLITE_UPDATE: "update"}

    def allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
        if action_code in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                           sqlite3.SQLITE_RECURSIVE):
            return True
        if action_code == sqlite3.SQLITE_TRANSACTION:
            return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
        if action_code == sqlite3.SQLITE_SAVEPOINT:
            return arg1 in ("BEGIN", "RELEASE", "ROLLBACK") and ("savepoint", arg2, None) in shapes
        if tool == lg.SUMMARIES_WRITE_OP:
            if action_code == sqlite3.SQLITE_PRAGMA:  # FTS5 reads data_version, a read-only pragma
                return arg1 == "data_version" and arg2 is None
            verb = verbs.get(action_code)
            if verb is None or db_name != "main":
                return False
            return (verb, arg1, arg2 if verb == "update" else None, trigger_or_view) in SUMMARIES_WRITES
        if tool == "engram_update_task":
            # A status change compiles the retract trigger on `nodes`, which writes the text index; the index
            # reads data_version (a read-only pragma). Admitted from that one named trigger only.
            if action_code == sqlite3.SQLITE_PRAGMA:
                return arg1 == "data_version" and arg2 is None
            if (action_code == sqlite3.SQLITE_INSERT and arg1 == "nodes_fts"
                    and trigger_or_view == "nodes_retract_remove_from_fts"):
                return True
        if tool in lg.CREATE_WRITE_OPS:
            # A new node fires the text-index trigger (FTS5 reads data_version, a read-only pragma) and gets a vec
            # mirror row: both are virtual tables with shadow tables of their own, admitted write by write.
            if action_code == sqlite3.SQLITE_PRAGMA:
                return arg1 == "data_version" and arg2 is None
            if _is_vec_table(arg1) or _is_fts_table(arg1):
                verb = verbs.get(action_code)
                column = arg2 if verb == "update" else None
                return db_name == "main" and (verb, arg1, column, trigger_or_view) in CREATE_INDEX_WRITES
        verb = verbs.get(action_code)
        if verb is None or db_name != "main":
            return False
        return (verb, arg1, arg2 if verb == "update" else None) in shapes

    return allows


#: The longest a tool write waits, after its commit, for the locks of its post-commit step; then the step is
#: skipped and the reply says so.
TOOL_POST_COMMIT_WAIT_SECONDS = 2.0
#: What that wait leaves of the request deadline for building and sending the reply.
TOOL_POST_COMMIT_REPLY_RESERVE = 0.5
#: The longest `engram_derive`'s structure walk runs after its commit (#5551); then the reply says the warnings were
#: not computed. The walk also stops TOOL_POST_COMMIT_REPLY_RESERVE before the request deadline, which is shorter
#: than the client's 8 s wait: past it the owner drops the reply. That min() with the request deadline is what
#: protects the reply; this number alone does not. A judgement: about twice the worst walk measured (935 ms: PR
#: #5531's body, 420-935 ms for 20 deep premises on a store of 33,001 nodes and 51,996 edges).
TOOL_STRUCTURE_WALK_SECONDS = 2.0

#: The rejection whose `detail` is the reply of a tool body that rolled itself back (#5437).
TOOL_BODY_ROLLED_BACK = "tool_body_rolled_back"


def _tool_write_param_refusal(tool: str, params) -> "dict | None":
    """None = valid: exactly {payload_json: str, request_id}. Nothing the caller sent is echoed."""
    if (not isinstance(params, dict) or set(params) != {"payload_json", "request_id"}
            or not isinstance(params["payload_json"], str)):
        return _df_rejection(
            "invalid_params", f"{tool} takes exactly two parameters, payload_json (a string) and request_id"
            + (" (it takes no blocks)" if isinstance(params, dict) and "blocks" in params else ""),
            'send {"payload_json": "<the tool\'s argument string>", "request_id": "<a fresh id>"}')
    return _fill_request_id_refusal(params["request_id"])


_BLOCK_VECTOR_KEYS = frozenset({"vector", "text_sha256", "epoch"})
_BLOCK_EPOCH_KEYS = frozenset({"model", "dimension", "normalisation"})
_BLOCK_FAILURE_KEYS = frozenset({"detail", "revive_attempted_at", "revive_result", "next_revive_not_before"})
_BLOCK_REVIVE_RESULTS = frozenset({"still-failing", "cooldown"})


def _is_timestamp(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _create_block_ok(block) -> bool:
    """The SHAPE of a create's `embedding` block: exactly one of the three kinds, closed at both levels. A vector's
    numbers, its text and its model are checked after the replay check (`_tool_write_execute` and the body)."""
    if not isinstance(block, dict):
        return False
    if set(block) == {"skipped"}:
        return block["skipped"] is True
    if set(block) == {"failure"}:
        failure = block["failure"]
        if not isinstance(failure, dict) or set(failure) != _BLOCK_FAILURE_KEYS:
            return False
        if not all(isinstance(value, str) for value in failure.values()):
            return False
        # The result and the two times are stored in the write ledger, which holds no free text.
        return (failure["revive_result"] in _BLOCK_REVIVE_RESULTS
                and _is_timestamp(failure["revive_attempted_at"]) and _is_timestamp(failure["next_revive_not_before"]))
    if set(block) != _BLOCK_VECTOR_KEYS:
        return False
    return (isinstance(block["vector"], list) and isinstance(block["text_sha256"], str)
            and isinstance(block["epoch"], dict) and set(block["epoch"]) == _BLOCK_EPOCH_KEYS)


def _create_write_param_refusal(tool: str, params) -> "dict | None":
    """None = valid: exactly {payload_json: str, request_id, embedding}. Nothing the caller sent is echoed."""
    if (not isinstance(params, dict) or set(params) != {"payload_json", "request_id", "embedding"}
            or not isinstance(params["payload_json"], str) or not _create_block_ok(params["embedding"])):
        return _df_rejection(
            "invalid_params",
            f"{tool} takes exactly three parameters, payload_json (a string), request_id and embedding (one of "
            "{vector, text_sha256, epoch}, {failure} or {skipped: true}); it takes no blocks"
            if isinstance(params, dict) and "blocks" in params else
            f"{tool} takes exactly three parameters, payload_json (a string), request_id and embedding (one of "
            "{vector, text_sha256, epoch}, {failure} or {skipped: true})",
            "put the MCP server and the owner on the same build")
    return _fill_request_id_refusal(params["request_id"])


def _blocks_write_param_refusal(tool: str, params) -> "dict | None":
    """None = valid: exactly {payload_json: str, request_id, blocks}, `blocks` a dict by role whose roles are
    known and whose every block that is not None is one of the three kinds. `embedding` is refused here. Nothing the
    caller sent is echoed, not a role name either."""
    if (not isinstance(params, dict) or set(params) != {"payload_json", "request_id", "blocks"}
            or not isinstance(params["payload_json"], str) or not isinstance(params["blocks"], dict)):
        return _df_rejection(
            "invalid_params",
            f"{tool} takes exactly three parameters, payload_json (a string), request_id and blocks (a set of "
            "vector blocks by role); it takes no embedding",
            "put the MCP server and the owner on the same build")
    return _fill_request_id_refusal(params["request_id"])


def _blocks_digest_form(blocks: dict) -> dict:
    """What a set of vector blocks stands for in the digest of a request: each role's key, kind, text hash and
    epoch, and a failure's values. Only the arrays of numbers are left out: they follow from the text and the
    model, and a retry that embeds again may differ in a bit. A role sent as null stays different from a role not
    sent."""
    return {role: ({key: value for key, value in block.items() if key != "vector"} | (
        {"vector": True} if isinstance(block, dict) and "vector" in block else {})) if isinstance(block, dict) else block
            for role, block in blocks.items()}


def _server_facts_refusal(tool: str, detail: str) -> dict:
    """The refusal of a tool write for its `server_facts`. `detail` names the tool; nothing sent is echoed."""
    return _df_rejection("invalid_server_facts", detail, "put the MCP server and the owner on the same build")


class _UseRewardGuard:
    """Per-op state for the authorizer: the denials seen, and the two phases in which a transaction COMMIT /
    ROLLBACK is the handler's own (a COMMIT issued from inside the shared function would be a partial commit)."""

    def __init__(self, allows=None, vec_allows=None, *, records: bool = False) -> None:
        # `records`: a RECORDING op (engramd_ledger.RECORDING_OPS) may also run the ledger's own statement shapes.
        self._records = records
        # `vec_allows`: an optional extra pure predicate consulted ONLY while `vec_phase` is open (the fill op's vec
        # mirror, #3879): the admissions that are legitimate inside the mirror and nowhere else.
        self._vec_allows = vec_allows
        self.vec_phase = False
        # The op's pure allowlist: `_use_reward_allows` by default, `_moment_cursor_allows` for the second write
        # (#3856). One guard, one set of COMMIT / ROLLBACK / busy-PRAGMA phases, two allowlists.
        self._allows = allows if allows is not None else _use_reward_allows
        self.denials: list = []
        self.allow_commit = False
        self.allow_rollback = False
        self.allow_busy_pragma = False  # the handler's own busy_timeout restore, even if the permissive restore failed
        self.allow_fk_pragma = False  # a tool write's own foreign_keys switch, outside its transaction (#5437)
        self.allow_schema_reset = False  # a create's one reparse of the schema, outside its transaction (#5473)

    def reset(self) -> None:
        """A fresh attempt (after a busy rollback): no denials carried over, the handler's phases closed."""
        self.denials.clear()
        self.allow_commit = False
        self.allow_rollback = False

    def authorizer(self, action_code, arg1, arg2, db_name, trigger_or_view):
        if self.allow_busy_pragma and action_code == sqlite3.SQLITE_PRAGMA and arg1 == "busy_timeout":
            return sqlite3.SQLITE_OK
        if self.allow_fk_pragma and action_code == sqlite3.SQLITE_PRAGMA and arg1 == "foreign_keys":
            return sqlite3.SQLITE_OK
        if self.allow_schema_reset and action_code == sqlite3.SQLITE_PRAGMA and arg1 == "writable_schema":
            return sqlite3.SQLITE_OK
        if action_code == sqlite3.SQLITE_TRANSACTION and (
            (arg1 == "COMMIT" and not self.allow_commit) or (arg1 == "ROLLBACK" and not self.allow_rollback)
        ):
            self.denials.append((action_code, arg1, arg2, db_name, trigger_or_view))
            return sqlite3.SQLITE_DENY
        if self._records and lg.admits(action_code, arg1, arg2, db_name, trigger_or_view):
            return sqlite3.SQLITE_OK
        if self._allows(action_code, arg1, arg2, db_name, trigger_or_view):
            return sqlite3.SQLITE_OK
        if self.vec_phase and self._vec_allows is not None and self._vec_allows(
                action_code, arg1, arg2, db_name, trigger_or_view):
            return sqlite3.SQLITE_OK
        self.denials.append((action_code, arg1, arg2, db_name, trigger_or_view))
        return sqlite3.SQLITE_DENY


# ---------------------------------------------------------------------------
# The unblock run (#4421): session-keyed working state held by the owner in a FILE, not in the store
# ---------------------------------------------------------------------------
#
# A focused unblock of a derivation holds a SET of premise ids per Claude Code session, so a resolve reply can say what is
# next for THAT set. It is session working state, not a claim: it lives in `$ENGRAM_HOME/unblock-runs.json`, written only
# by this owner (the single writer), atomically (temp file in the same directory, fsync, rename), mode 0600, no schema
# change. The session key is supplied by the MCP server from its own environment and arrives in the request params; the
# owner never guesses it. Shape:
#   {"version": 1, "runs": {"<session_key>": {"targets": [sorted ids], "started_by": "derive_refusal" | "explicit",
#                                              "started_at": iso, "last_used_at": iso, "expires_at": iso}}}
# TTL: 24 h idle-sliding (every `get` with touch slides it). An expired run is STICKY: every `get` reports it in `expired`
# and changes nothing (no removal, no slide, no rewrite); only `start` (replaces it) and `end` (removes it) delete it, both
# request_id deduped, so a lost reply cannot silence the notice. A file that cannot be read or fails
# validation is LOUD (logged at owner start, refused by name on every call) and is never treated as "no run".
UNBLOCK_RUNS_FILENAME = "unblock-runs.json"
UNBLOCK_RUN_TTL_SECONDS = 24 * 3600
# Entries of sessions that never call again are only removed when THEIR session calls start/end, so every `save` also drops entries
# whose `expires_at` is more than this far in the past. 7 days keeps the expiry notice available for a week;
# a live or recently expired run is never pruned.
UNBLOCK_RUN_EXPIRED_RETENTION_SECONDS = 7 * 24 * 3600
UNBLOCK_RUN_STARTED_BY = frozenset({"derive_refusal", "explicit"})
UNBLOCK_RUN_MAX_TARGETS = 500
UNBLOCK_RUN_ID_MAX_BYTES = 256
UNBLOCK_RUN_FILE_MODE = 0o600


class UnblockStateError(Exception):
    """The unblock-run file is unreadable or fails validation. `str()` names the path and the cause."""

    def __init__(self, path, cause: str) -> None:
        self.path = str(path)
        self.cause = cause
        super().__init__(f"{self.path}: {cause}")


def _unblock_ts(value, what: str, path) -> datetime:
    if not isinstance(value, str):
        raise UnblockStateError(path, f"{what} is not a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise UnblockStateError(path, f"{what} is not an ISO timestamp ({value!r})") from None
    if parsed.tzinfo is None:
        raise UnblockStateError(path, f"{what} has no timezone ({value!r})")
    return parsed


class UnblockRunStore:
    """Pure file store behind the three owner methods. No locking here: the owner serialises every call under its own
    `_unblock_lock`. `now` is always passed in (the owner's `_unblock_now`), so a test drives the clock."""

    def __init__(self, path) -> None:
        self.path = Path(path)

    def load(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": 1, "runs": {}}
        except (OSError, ValueError) as exc:
            raise UnblockStateError(self.path, f"unreadable ({type(exc).__name__}: {exc})") from None
        try:
            state = json.loads(raw)
        except ValueError as exc:
            raise UnblockStateError(self.path, f"not valid JSON ({exc})") from None
        if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("runs"), dict):
            raise UnblockStateError(self.path, 'not an object of the form {"version": 1, "runs": {...}}')
        for key, run in state["runs"].items():
            if not isinstance(run, dict):
                raise UnblockStateError(self.path, f"run {key!r} is not an object")
            targets = run.get("targets")
            if (not isinstance(targets, list) or not targets
                    or not all(isinstance(t, str) and t for t in targets)):
                raise UnblockStateError(self.path, f"run {key!r}: targets is not a non-empty list of ids")
            if run.get("started_by") not in UNBLOCK_RUN_STARTED_BY:
                raise UnblockStateError(self.path, f"run {key!r}: started_by is not one of {sorted(UNBLOCK_RUN_STARTED_BY)}")
            for field in ("started_at", "last_used_at", "expires_at"):
                _unblock_ts(run.get(field), f"run {key!r}: {field}", self.path)
        return state

    def save(self, state: dict, now: datetime) -> None:
        """Atomic: temp file in the same directory (created 0600 by mkstemp, re-asserted), fsync, rename, fsync the directory.
        Every save first drops entries expired more than UNBLOCK_RUN_EXPIRED_RETENTION_SECONDS ago (abandoned sessions)."""
        cutoff = now - timedelta(seconds=UNBLOCK_RUN_EXPIRED_RETENTION_SECONDS)
        for key in [k for k, run in state["runs"].items()
                    if _unblock_ts(run["expires_at"], "expires_at", self.path) < cutoff]:
            del state["runs"][key]
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".unblock-runs.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), UNBLOCK_RUN_FILE_MODE)
                handle.write(json.dumps(state, indent=2, sort_keys=True).encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            dir_fd = os.open(str(directory), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass  # a directory fsync is best-effort durability; the rename already happened

    def _expired(self, run: dict, now: datetime) -> bool:
        return now > _unblock_ts(run["expires_at"], "expires_at", self.path)

    def get(self, session: str, touch: bool, now: datetime) -> dict:
        state = self.load()
        run = state["runs"].get(session)
        if run is None:
            return {"run": None, "expired": None}
        if self._expired(run, now):
            # STICKY: an expired entry is reported by EVERY read and is neither removed, slid nor rewritten here. A
            # read is not idempotent-safe to consume (reads carry no request-id dedupe, so a lost reply would silence
            # the notice for good). Only `start` (replaces it) and `end` (removes it) delete it, and both are
            # request_id deduped; the retention prune in `save` is the backstop for sessions that never call again.
            return {"run": None, "expired": {"targets": list(run["targets"]), "expired_at": run["expires_at"]}}
        if touch:
            run["last_used_at"] = now.isoformat()
            run["expires_at"] = (now + timedelta(seconds=UNBLOCK_RUN_TTL_SECONDS)).isoformat()
            self.save(state, now)
        return {"run": copy.deepcopy(run), "expired": None}

    def start(self, session: str, targets: list, started_by: str, now: datetime) -> dict:
        state = self.load()
        existing = state["runs"].get(session)
        replaced = None
        expired = None
        if existing is not None:
            if not self._expired(existing, now):
                replaced = {"targets": list(existing["targets"])}
            else:
                # Overwriting an expired entry removes its notice from later reads: deliver it in THIS reply, `replaced` stays null.
                expired = {"targets": list(existing["targets"]), "expired_at": existing["expires_at"]}
        run = {
            "targets": sorted(set(targets)),
            "started_by": started_by,
            "started_at": now.isoformat(),
            "last_used_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=UNBLOCK_RUN_TTL_SECONDS)).isoformat(),
        }
        state["runs"][session] = run
        self.save(state, now)
        out = {"run": copy.deepcopy(run), "replaced": replaced}
        if expired is not None:
            out["expired"] = expired
        return out

    def end(self, session: str, now: datetime) -> dict:
        state = self.load()
        run = state["runs"].pop(session, None)
        if run is None:
            return {"ended": None}
        self.save(state, now)
        if self._expired(run, now):
            # an expired run is no run, but removing it here ends its notice, so deliver it in THIS reply
            return {"ended": None, "expired": {"targets": list(run["targets"]), "expired_at": run["expires_at"]}}
        return {"ended": {"targets": list(run["targets"])}}


def _unblock_str_refusal(value, what: str) -> "dict | None":
    if (not isinstance(value, str) or value == ""
            or len(value.encode("utf-8", "surrogatepass")) > UNBLOCK_RUN_ID_MAX_BYTES):
        return _df_rejection(
            "unblock_params_shape", f"'{what}' must be a non-empty string of at most {UNBLOCK_RUN_ID_MAX_BYTES} UTF-8 bytes",
            "send the session key the MCP server resolved from its environment")
    return None


def _unblock_params_refusal(method: str, params, keys: frozenset) -> "dict | None":
    """Shared shape check: params is a dict with EXACTLY `keys` (no extra, none missing), a valid session_key; then the
    per-method fields. None = valid. Touches no file."""
    if not isinstance(params, dict) or set(params) != set(keys):
        return _df_rejection(
            "unblock_params_shape", f"{method} params must be a dict with exactly the keys {sorted(keys)}",
            "send exactly those keys; the session key comes from the MCP server's environment, never from the agent")
    if "session_key" in keys:
        refusal = _unblock_str_refusal(params["session_key"], "session_key")
        if refusal is not None:
            return refusal
    if "touch" in keys and not isinstance(params["touch"], bool):
        return _df_rejection("unblock_params_shape", "'touch' must be a JSON boolean", "send true or false")
    if "targets" in keys:
        targets = params["targets"]
        if not isinstance(targets, list) or not targets or len(targets) > UNBLOCK_RUN_MAX_TARGETS:
            return _df_rejection(
                "unblock_params_shape", f"'targets' must be a non-empty list of at most {UNBLOCK_RUN_MAX_TARGETS} ids",
                "send the premise ids the run is for")
        for i, t in enumerate(targets):
            refusal = _unblock_str_refusal(t, f"targets[{i}]")
            if refusal is not None:
                return refusal
        if "started_by" in keys and params["started_by"] not in UNBLOCK_RUN_STARTED_BY:
            return _df_rejection(
                "unblock_params_shape", f"'started_by' must be one of {sorted(UNBLOCK_RUN_STARTED_BY)}",
                "send 'explicit' or 'derive_refusal'")
    return None


def _unblock_state_rejection(exc: UnblockStateError) -> dict:
    return _df_rejection(
        "unblock_state_unreadable", f"the unblock-run file is unusable: {exc}",
        f"repair or remove {exc.path} (it is never overwritten or read as 'no run' while it is bad); "
        "until then use engram_cascade_frontier(node_id=...) after each resolve")


# ---------------------------------------------------------------------------
# The second write: the typed `advance_moment_cursor` op (#3856, U13 of #2652, phase 2)
# ---------------------------------------------------------------------------
#
# The shared function `engram_moment_cursor.advance_moment_cursor` advances `metadata.special_moment_cursor` in ONE
# compare-and-set UPDATE. NO request_id and no dedupe store: a replay is harmless (a retry after COMMIT finds
# from + 1 and answers `stale`). The client supplies ONLY {person_id, from_cursor}; the owner computes the target.
MOMENT_CURSOR_PERSON_ID_MAX_BYTES = 256

# What U11's pinned property ("no column the op writes is one a trigger fires on") CANNOT be here: the metadata
# JSON guard trigger fires on EVERY metadata update. So the property is a NAMED allow-set: every trigger on `nodes`
# that can fire on `UPDATE nodes SET metadata` must be in it (pinned against sqlite_master by a test). A new trigger
# on `metadata` is NOT admitted by editing this set to make a cell pass; it is reported to the design seat.
MOMENT_CURSOR_ADMITTED_TRIGGERS = frozenset({"nodes_metadata_json_guard_update"})

# Column-exact allowlist, MEASURED (authorizer-recorded) over real runs of the shared function on the real schema
# (applied / stale / not_person / not_object and the read-back SELECT): reads of nodes.id / type / is_current /
# metadata; ONE UPDATE target, nodes.metadata; the four json functions (json_valid arrives through the guard
# trigger's WHEN clause and body; RAISE(ABORT) itself needs no authorization code).
MOMENT_CURSOR_READ_COLUMNS = frozenset({"id", "type", "is_current", "metadata"})
MOMENT_CURSOR_UPDATE_COLUMNS = frozenset({"metadata"})
MOMENT_CURSOR_FUNCTIONS = frozenset({"json_set", "json_type", "json_extract", "json_valid"})


def _moment_cursor_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The op-scoped allowlist (pure) for `advance_moment_cursor`: True iff this authorizer call is one the op
    needs. Everything else (INSERT, DELETE, other columns / tables / attached dbs, PRAGMA, DDL, other functions,
    SAVEPOINT) is False. A statement originating in a trigger is admitted only if that trigger is NAMED in
    MOMENT_CURSOR_ADMITTED_TRIGGERS (the metadata JSON guard), and is then held to the same rules."""
    if trigger_or_view is not None and trigger_or_view not in MOMENT_CURSOR_ADMITTED_TRIGGERS:
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    if action_code == sqlite3.SQLITE_READ:
        return db_name == "main" and arg1 == "nodes" and arg2 in MOMENT_CURSOR_READ_COLUMNS
    if action_code == sqlite3.SQLITE_UPDATE:
        return db_name == "main" and arg1 == "nodes" and arg2 in MOMENT_CURSOR_UPDATE_COLUMNS
    if action_code == sqlite3.SQLITE_FUNCTION:
        return arg2 in MOMENT_CURSOR_FUNCTIONS
    if action_code == sqlite3.SQLITE_TRANSACTION:
        return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
    return False


def _moment_cursor_param_refusal(params) -> "dict | None":
    """Validate an `advance_moment_cursor` request; None = valid, else the wire rejection. EACH violation has its
    own named reason, checked in this order: (1) not a dict with exactly the keys 'person_id' and 'from_cursor'
    (an extra key, `request_id` included, or a missing one); (2) person_id: not a str, empty, over
    MOMENT_CURSOR_PERSON_ID_MAX_BYTES UTF-8 bytes (counted with surrogatepass), a lone surrogate (cannot be
    bound); (3) from_cursor: not an int (a bool, float, str, null, list, dict), outside [-(2**53), 2**53).
    Touches no connection, so a refused call executes no statement."""
    p = "advance_moment_cursor_"
    if not isinstance(params, dict) or set(params) != {"person_id", "from_cursor"}:
        return _df_rejection(
            p + "params_shape",
            "advance_moment_cursor params must be a dict with exactly the keys 'person_id' and 'from_cursor'",
            "send exactly {person_id, from_cursor}; there is no request_id and no target value")
    person_id, from_cursor = params["person_id"], params["from_cursor"]
    if not isinstance(person_id, str):
        return _df_rejection(p + "person_id_not_str", f"'person_id' must be a string, got {type(person_id).__name__}",
                             "send 'person_id' as a string")
    if person_id == "":
        return _df_rejection(p + "person_id_empty", "'person_id' is the empty string", "send a real person id")
    if len(person_id.encode("utf-8", "surrogatepass")) > MOMENT_CURSOR_PERSON_ID_MAX_BYTES:
        return _df_rejection(p + "person_id_too_long", f"'person_id' exceeds {MOMENT_CURSOR_PERSON_ID_MAX_BYTES} UTF-8 bytes",
                             f"ids are capped at {MOMENT_CURSOR_PERSON_ID_MAX_BYTES} bytes; send the real id")
    try:
        person_id.encode("utf-8")
    except UnicodeEncodeError:
        return _df_rejection(p + "person_id_not_utf8", "'person_id' contains a lone surrogate, which cannot be bound as a SQL parameter",
                             "send a well-formed string")
    if isinstance(from_cursor, bool) or not isinstance(from_cursor, int):
        return _df_rejection(p + "from_cursor_not_int", f"'from_cursor' must be an integer, got {type(from_cursor).__name__}",
                             "send 'from_cursor' as the integer cursor you read")
    if not (-(2 ** 53) <= from_cursor < 2 ** 53):
        return _df_rejection(p + "from_cursor_out_of_range", "'from_cursor' is outside [-(2**53), 2**53)",
                             "send the cursor you read; values outside the JSON-safe range are refused")
    return None


# ---------------------------------------------------------------------------
# The third and fourth writes: `fill_embeddings` and `finish_embedding_regen` (#3879, U16 of #2652)
# ---------------------------------------------------------------------------
#
# The regenerate-embeddings tool keeps computing vectors (no owner path loads a model); the owner gets the WRITES.
# `fill_embeddings` is a validated compare-and-set of `nodes.embedding` for up to 50 nodes (+ a reported best-effort
# `vec_nodes` mirror); `finish_embedding_regen` rebuilds the FTS index on the owner's connection and runs today's
# clear-or-finalize restore-flag branch through the SAME engram_core functions with `respect_lease=True`.
FILL_EMBEDDINGS_MAX_ITEMS = 50  # per call; enforced before any SQL
# The store's embedding dimension. engram_core has no single constant for it (the 384 is a literal in the vec0 DDL
# `embedding float[384]` and in the vec mirror's `len(vector) == 384`): a test ties this constant to those literals.
FILL_EMBEDDINGS_DIM = 384
FILL_EMBEDDINGS_VEC_SAVEPOINT = "engram_fill_vec"  # the vec mirror's own SAVEPOINT: a vec failure never poisons the fill

# MEASURED (authorizer-recorded over real runs on the real schema, which carries the nine pinned `nodes` triggers):
# NO trigger or view fires on `UPDATE nodes SET embedding` (every trigger on `nodes` is on metadata / status /
# is_current / claim-and-text columns), and none fires during the FTS rebuild or the restore-flag writes (the finish op
# never writes `nodes`). So the set of triggers whose statements either op admits BY NAME is empty, pinned against
# sqlite_master (USE_REWARD_NODES_TRIGGERS_PINNED) by a test, with a positive control that a claim UPDATE does fire one.
FILL_EMBEDDINGS_ADMITTED_TRIGGERS: frozenset = frozenset()
FINISH_EMBEDDING_REGEN_ADMITTED_TRIGGERS: frozenset = frozenset()

# fill: column-exact allowlist, MEASURED: reads of nodes.id / is_current / embedding, ONE update target nodes.embedding.
FILL_EMBEDDINGS_READ_COLUMNS = frozenset({"id", "is_current", "embedding"})
FILL_EMBEDDINGS_UPDATE_COLUMNS = frozenset({"embedding"})
# The vec0 table and its shadow tables. NOT measurable on a Python whose sqlite3 cannot load an extension (the macOS
# framework Python): the names are vec0's documented shadow set for one TEXT-keyed vector column. A name missing here
# is a denial INSIDE the vec savepoint, which degrades to `vec_mirrored: false` (reported, the nodes writes stand)
# rather than failing the fill.
_VEC_TABLE_NAME = re.compile(
    r"^vec_nodes(_(chunks|rowids|info|auxiliary|vector_chunks\d{2}|metadatachunks\d{2}|metadatatext\d{2}))?$")

# finish: MEASURED over the clear branch, the finalize branch (set and clear), a missing nodes_fts (the restore case: the
# CREATE VIRTUAL TABLE and its shadow tables), a stale under-indexed nodes_fts (the DROP + CREATE repair) and a missing
# embedding_restore_state table (the core function's CREATE TABLE IF NOT EXISTS).
FINISH_NODES_READ_COLUMNS = frozenset({
    "ROWID", "id", "type", "claim", "quoted_text", "interpretation", "trigger_text", "recall_summary", "recall_keywords",
    "status", "is_current", "embedding", "source_title", "predicted_event",
})
FINISH_RESTORE_STATE_READ_COLUMNS = frozenset({"singleton_key", "not_fully_restored", "null_count", "cause", "updated_at"})
FINISH_RESTORE_STATE_UPDATE_COLUMNS = frozenset({"not_fully_restored", "null_count", "cause", "updated_at"})
FINISH_FUNCTIONS = frozenset({"coalesce", "count"})
FINISH_PRAGMAS = frozenset({"user_version", "data_version"})


def _is_vec_table(name) -> bool:
    return isinstance(name, str) and _VEC_TABLE_NAME.match(name) is not None


def _is_fts_table(name) -> bool:
    """The `nodes_fts` family: the virtual table, its shadow tables (`nodes_fts_data` / `_idx` / `_docsize` / `_config`),
    the optional `nodes_fts_vocab`, and the shadow tables' auto-indexes."""
    return isinstance(name, str) and (
        name == "nodes_fts" or name.startswith("nodes_fts_") or name.startswith("sqlite_autoindex_nodes_fts_"))


def _fill_embeddings_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The op-scoped allowlist (pure) for `fill_embeddings`: True iff this authorizer call is one the op needs.
    Everything else (any other column / table / attached db, INSERT / DELETE on `nodes`, DDL, PRAGMA, other functions,
    other savepoints) is False. A statement originating in a trigger or view is admitted only if that trigger is
    NAMED in FILL_EMBEDDINGS_ADMITTED_TRIGGERS (empty: none fires). The vec mirror's statements run inside the op's
    own savepoint and may touch only the vec0 table and its shadow tables."""
    if trigger_or_view is not None and trigger_or_view not in FILL_EMBEDDINGS_ADMITTED_TRIGGERS:
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    if action_code == sqlite3.SQLITE_READ:
        return db_name == "main" and (
            (arg1 == "nodes" and arg2 in FILL_EMBEDDINGS_READ_COLUMNS) or _is_vec_table(arg1))
    if action_code == sqlite3.SQLITE_UPDATE:
        return db_name == "main" and (
            (arg1 == "nodes" and arg2 in FILL_EMBEDDINGS_UPDATE_COLUMNS) or _is_vec_table(arg1))
    if action_code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
        return db_name == "main" and _is_vec_table(arg1)
    if action_code == sqlite3.SQLITE_TRANSACTION:
        return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
    if action_code == sqlite3.SQLITE_SAVEPOINT:
        return arg1 in ("BEGIN", "RELEASE", "ROLLBACK") and arg2 == FILL_EMBEDDINGS_VEC_SAVEPOINT
    return False


def _fill_vec_phase_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The admissions that hold ONLY while the vec mirror runs (the guard's `vec_phase`; the guard consults this after
    `_fill_embeddings_allows` has said no). MEASURED by Borges on Linux (PR #3900, SQLite 3.53.0, sqlite_vec 0.1.9) as
    the complete set of authorizer calls outside the `vec_nodes` name family made by the mirror's sequence at that time
    (SAVEPOINT, DELETE, INSERT, ROLLBACK TO, RELEASE; since #5530 the DELETE is a SELECT, and a present row takes an
    UPDATE in place of the INSERT) on `vec0(node_id TEXT PRIMARY KEY, embedding float[384])`:
      - SQLITE_READ on table `x`, column `node_id`: vec0's constructor declares its schema under the name `x`.
      - SQLITE_FUNCTION `max`.
    Nothing else: not column `embedding` of `x` (not requested in the census; this Mac cannot load vec0, so it was
    not measured here and is left out), not another function (`load_extension` included), not a trigger-originated
    statement. A request in the census that is missing here degrades the mirror to `vec_mirrored: false`."""
    if trigger_or_view is not None:
        return False
    if action_code == sqlite3.SQLITE_READ:
        return db_name == "main" and arg1 == "x" and arg2 == "node_id"
    if action_code == sqlite3.SQLITE_FUNCTION:
        return arg2 == "max"
    return False


def _finish_embedding_regen_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The op-scoped allowlist (pure) for `finish_embedding_regen`. The op never writes `nodes`; it may read the
    columns the restore-flag recount reads, write the FTS family and the restore-state row, and run the DDL the FTS
    rebuild and the restore-state table's lazy create need (all confined to those names). A trigger-originated
    statement is admitted only if NAMED in FINISH_EMBEDDING_REGEN_ADMITTED_TRIGGERS (empty)."""
    if trigger_or_view is not None and trigger_or_view not in FINISH_EMBEDDING_REGEN_ADMITTED_TRIGGERS:
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    if action_code == sqlite3.SQLITE_READ:
        if _is_fts_table(arg1):  # `count(*)` over a shadow table reports db_name None and an empty column
            return db_name in ("main", None)
        return db_name == "main" and (
            (arg1 == "nodes" and arg2 in FINISH_NODES_READ_COLUMNS)
            or (arg1 == "embedding_restore_state" and arg2 in FINISH_RESTORE_STATE_READ_COLUMNS)
            or arg1 == "sqlite_master")
    if action_code == sqlite3.SQLITE_UPDATE:
        return db_name == "main" and (
            (arg1 == "embedding_restore_state" and arg2 in FINISH_RESTORE_STATE_UPDATE_COLUMNS) or arg1 == "sqlite_master")
    if action_code == sqlite3.SQLITE_INSERT:
        return db_name == "main" and (arg1 in ("embedding_restore_state", "sqlite_master") or _is_fts_table(arg1))
    if action_code == sqlite3.SQLITE_DELETE:
        return db_name == "main" and (arg1 == "sqlite_master" or _is_fts_table(arg1))
    if action_code == sqlite3.SQLITE_CREATE_TABLE:
        return db_name == "main" and (arg1 == "embedding_restore_state" or _is_fts_table(arg1))
    if action_code in (sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE):
        return db_name == "main" and _is_fts_table(arg1)
    if action_code in (sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE):
        return db_name == "main" and arg1 in ("nodes_fts", "nodes_fts_vocab") and arg2 in ("fts5", "fts5vocab")
    if action_code == sqlite3.SQLITE_PRAGMA:
        return (arg1 == "table_info" and arg2 in ("nodes", "nodes_fts")) or arg1 in FINISH_PRAGMAS
    if action_code == sqlite3.SQLITE_FUNCTION:
        return arg2 in FINISH_FUNCTIONS
    if action_code == sqlite3.SQLITE_TRANSACTION:
        return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
    return False


# ---------------------------------------------------------------------------
# The seventh write: `publish_prepared_embeddings` (#4651 part A, slice A2)
# ---------------------------------------------------------------------------
#
# The owner publishes ALREADY-ENCODED vectors through the ONE shared primitive,
# `engram_embedding_publish.publish_embedding` in prepared mode, on its own connection. The model stays out of the owner;
# the compare-and-swap and ALL verification live in the primitive, identically in both contexts (in-process and owner),
# so this op adds no second validator, no second debt-clearer and no encoding. The op is gated by the routing flag
# `engramd.repair_embeddings_via_owner` (default OFF), read PER CALL from this owner's own config.
PUBLISH_PREPARED_FLAG_KEY = "repair_embeddings_via_owner"
# A STARTING POINT, not a claim: U16's fill cap, kept so the two ops hold the writer for a comparable time. A later
# writer-hold measurement of a 50-item publish (each item also reads the recipe and verifies both vector stores) may
# change it.
PUBLISH_PREPARED_MAX_ITEMS = 50

# MEASURED with a recording authorizer on the real schema (the nine pinned `nodes` triggers included), running the
# primitive in prepared mode on a fresh vec0-loaded connection over: a refresh without a marker, a refresh that clears a
# marker, a mirror failure (ROLLBACK TO + the marker SET), a malformed-metadata deferral and a recipe deferral. The
# recorded set is pinned by tests/test_4651_a2_owner_op.py, which RE-MEASURES at test time, so a change to the primitive
# reddens it with this code untouched.
#   reads of `nodes`: the six recipe columns of `_embedding_text_for_node`, plus id, is_current, embedding, metadata;
#   updates: `nodes.embedding` and `nodes.metadata` only;
#   `sqlite_master`: the vec-store existence check, columns type and name only;
#   the vec0 family EXACTLY as measured, not by name (see the PUBLISH_PREPARED_VEC_* tables below: the recorded
#   reads, the update of `vec_nodes.embedding` (a replaced vector stays in its chunk), the two recorded updates of
#   `vec_nodes_rowids` and the recorded inserts, among them the two chunk tables a new row can open; no delete and no
#   update on a chunk table; `vec_nodes_info`, `_auxiliary`, `_metadatachunks00` and `_metadatatext00` are denied),
#   vec0's own constructor read of `x.node_id` (no other column of `x`), and the SQL function `max`;
#   savepoint: the primitive's own name, BEGIN / RELEASE / ROLLBACK.
# EXACTLY ONE trigger fires on `UPDATE OF metadata ON nodes`: `nodes_metadata_json_guard_update` (BEFORE UPDATE OF
# metadata, `WHEN NEW.metadata IS NOT NULL AND NOT json_valid(NEW.metadata)`, body `SELECT RAISE(ABORT, ...)`). Its
# statements are admitted by NAME and column-exact: a SELECT, a read of `nodes.metadata`, the function `json_valid`.
# The trigger's SQL body is pinned (not its name) by the test: a body can write any table.
PUBLISH_PREPARED_ADMITTED_TRIGGERS = frozenset({"nodes_metadata_json_guard_update"})
PUBLISH_PREPARED_TRIGGER_FUNCTIONS = frozenset({"json_valid"})
PUBLISH_PREPARED_NODES_READ_COLUMNS = frozenset({
    "id", "is_current", "embedding", "metadata",
    "type", "claim", "source_title", "predicted_event", "recall_summary", "recall_keywords",
})
PUBLISH_PREPARED_NODES_UPDATE_COLUMNS = frozenset({"embedding", "metadata"})
PUBLISH_PREPARED_SQLITE_MASTER_READ_COLUMNS = frozenset({"type", "name"})
PUBLISH_PREPARED_FUNCTIONS = frozenset({"max"})
# The vec0 family, EXACTLY the recorded tuples (db `main`, outside any trigger). `_is_vec_table` is NOT used here: it
# admits the whole shadow family by name, and this op never touches most of it. The empty-string column is the
# `count(*)`-style read of a table. A replaced vector is an UPDATE of `vec_nodes.embedding`, so its row stays in its
# chunk; only a row with no mirror row yet is inserted, and that can open a chunk, hence the two chunk inserts. No
# delete is admitted on any of these tables. A SQLite or sqlite-vec build whose measured set differs reddens
# tests/test_4651_a2_owner_op.py (`test_a2`) and tests/test_vector_in_place_5530.py by design; re-record there before
# widening any of this.
PUBLISH_PREPARED_VEC_READ_COLUMNS = {
    "vec_nodes": frozenset({"embedding", "node_id"}),
    "vec_nodes_chunks": frozenset({"", "chunk_id"}),
    "vec_nodes_rowids": frozenset({"chunk_id", "chunk_offset", "id", "rowid"}),
}
PUBLISH_PREPARED_VEC_UPDATE_COLUMNS = {
    "vec_nodes": frozenset({"embedding"}),
    "vec_nodes_rowids": frozenset({"chunk_id", "chunk_offset"}),
}
PUBLISH_PREPARED_VEC_INSERT_TABLES = frozenset({
    "vec_nodes", "vec_nodes_rowids", "vec_nodes_chunks", "vec_nodes_vector_chunks00",
})  # INSERT, column None; there is no DELETE list
PUBLISH_PREPARED_SAVEPOINT = "recall_summary_vector_refresh"  # the primitive's own SAVEPOINT name


def _publish_prepared_vec_allows(action_code, arg1, arg2) -> bool:
    """The vec0-family admissions of `publish_prepared_embeddings` (pure; the caller has already required db `main`
    and no trigger): exactly the recorded tuples, table by table and column by column. Not `_is_vec_table`."""
    if action_code == sqlite3.SQLITE_READ:
        return arg2 in PUBLISH_PREPARED_VEC_READ_COLUMNS.get(arg1, ())
    if action_code == sqlite3.SQLITE_UPDATE:
        return arg2 in PUBLISH_PREPARED_VEC_UPDATE_COLUMNS.get(arg1, ())
    if action_code == sqlite3.SQLITE_INSERT:
        return arg2 is None and arg1 in PUBLISH_PREPARED_VEC_INSERT_TABLES
    return False


def _publish_prepared_embeddings_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The op-scoped allowlist (pure) for `publish_prepared_embeddings`: True iff this authorizer call is one the
    primitive's prepared mode (plus the op's own vec gate and read-back) makes. MEASURED, never copied from
    `_fill_embeddings_allows`, and the vec0 family is admitted EXACTLY as measured (its own predicate, not the shadow
    family by name): it reads more (the six recipe columns, `metadata`, the `sqlite_master` check), writes
    `nodes.metadata` too and names a different savepoint. Everything else (other columns, tables or databases, INSERT /
    DELETE on `nodes`, every DDL action, PRAGMA, ATTACH, other functions, other savepoints) is False. A statement
    originating in a trigger or view is admitted only if that trigger is NAMED in PUBLISH_PREPARED_ADMITTED_TRIGGERS,
    and then only the three things its body does."""
    if trigger_or_view is not None:
        if trigger_or_view not in PUBLISH_PREPARED_ADMITTED_TRIGGERS:
            return False
        if action_code == sqlite3.SQLITE_SELECT:
            return True
        if action_code == sqlite3.SQLITE_READ:
            return db_name == "main" and arg1 == "nodes" and arg2 == "metadata"
        if action_code == sqlite3.SQLITE_FUNCTION:
            return arg2 in PUBLISH_PREPARED_TRIGGER_FUNCTIONS
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    if action_code == sqlite3.SQLITE_READ:
        return db_name == "main" and (
            (arg1 == "nodes" and arg2 in PUBLISH_PREPARED_NODES_READ_COLUMNS)
            or (arg1 == "sqlite_master" and arg2 in PUBLISH_PREPARED_SQLITE_MASTER_READ_COLUMNS)
            or (arg1 == "x" and arg2 == "node_id")  # vec0's constructor declares its schema under the name `x`
            or _publish_prepared_vec_allows(action_code, arg1, arg2))
    if action_code == sqlite3.SQLITE_UPDATE:
        return db_name == "main" and (
            (arg1 == "nodes" and arg2 in PUBLISH_PREPARED_NODES_UPDATE_COLUMNS)
            or _publish_prepared_vec_allows(action_code, arg1, arg2))
    if action_code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
        return db_name == "main" and _publish_prepared_vec_allows(action_code, arg1, arg2)
    if action_code == sqlite3.SQLITE_TRANSACTION:
        return arg1 in ("BEGIN", "COMMIT", "ROLLBACK")
    if action_code == sqlite3.SQLITE_SAVEPOINT:
        return arg1 in ("BEGIN", "RELEASE", "ROLLBACK") and arg2 == PUBLISH_PREPARED_SAVEPOINT
    if action_code == sqlite3.SQLITE_FUNCTION:
        return arg2 in PUBLISH_PREPARED_FUNCTIONS
    return False


def _publish_prepared_param_refusal(params, dimension: int) -> "tuple[dict | None, dict, list]":
    """Validate a `publish_prepared_embeddings` request over ALL items; -> (refusal | None, epoch, items), where items is
    the list of `(node_id, vector, text_sha256)` in call order and `epoch` the `{model, dimension, normalisation}`
    dict. A refusal means NOTHING may be written. `dimension` is the primitive's `EMBED_DIMENSION` (imported by the
    handler at call time: one constant importing the other, no third literal). Check order (the first violated wins):
    (1) params is a dict with exactly {epoch, items}; (2) epoch is a dict with exactly {model, dimension, normalisation}
    (a str, an int that is not a bool, a str); (3) items is a list of 1 to PUBLISH_PREPARED_MAX_ITEMS; then per item in
    order: (4) a dict with exactly {node_id, vector, text_sha256}; (5) node_id: a str, non-empty, at most
    USE_REWARD_NODE_ID_MAX_BYTES UTF-8 bytes (counted with surrogatepass), no lone surrogate, not repeated in the call;
    (6) text_sha256 a str; (7) vector: a list of exactly `dimension` elements, each an int or a float and NOT a bool,
    each finite once converted to float (an int too large for a float is not finite). FINITE, AND WITHIN THE FLOAT32
    RANGE, ELSE THAT ITEM DEFERS: this validation only requires a finite float64, so a finite value beyond the float32
    range (for example 1e39) passes here and the primitive defers THAT item as `deferred / invalid_vector` (the call is
    still `ok` and the other items refresh); that is kept behaviour, pinned by a cell. All refusals are
    `invalid_params`, their detail BEGINNING with a stable machine token. The epoch is NOT compared with the store's
    here: the primitive compares it per item (`deferred / epoch_changed`), never as a whole-call refusal. The vectors are
    passed on exactly as sent (no normalisation): an int vector is stored as sent (`[1, 1, ...]`), which is what the
    in-process primitive writes when it is given ints, not a float rendering. Touches no connection."""
    p = "publish_prepared_embeddings params"
    empty_epoch: dict = {}
    if not isinstance(params, dict) or set(params) != {"epoch", "items"}:
        return _fill_rejection("params_shape", f"{p} must be a dict with exactly the keys 'epoch' and 'items'",
                               "send exactly {epoch, items}; the request_id travels on the wire, not in params"), empty_epoch, []
    epoch = params["epoch"]
    if not isinstance(epoch, dict) or set(epoch) != {"model", "dimension", "normalisation"}:
        return _fill_rejection("epoch_shape", "'epoch' must be a dict with exactly the keys 'model', 'dimension' and "
                               "'normalisation'", "send the epoch the vectors were encoded under"), empty_epoch, []
    if not isinstance(epoch["model"], str) or not isinstance(epoch["normalisation"], str):
        return _fill_rejection("epoch_field_type", "'epoch.model' and 'epoch.normalisation' must be strings",
                               "send the model id and the normalisation token the vectors were encoded under"), empty_epoch, []
    if isinstance(epoch["dimension"], bool) or not isinstance(epoch["dimension"], int):
        return _fill_rejection("epoch_field_type", "'epoch.dimension' must be an integer",
                               "send the vector dimension the vectors were encoded under"), empty_epoch, []
    items = params["items"]
    if not isinstance(items, list):
        return _fill_rejection("items_not_list", f"'items' must be a list, got {type(items).__name__}",
                               "send 'items' as a list"), empty_epoch, []
    if not items:
        return _fill_rejection("items_empty", "'items' is empty", "send at least one item"), empty_epoch, []
    if len(items) > PUBLISH_PREPARED_MAX_ITEMS:
        return _fill_rejection("items_too_many", f"'items' has more than {PUBLISH_PREPARED_MAX_ITEMS} entries",
                               f"send at most {PUBLISH_PREPARED_MAX_ITEMS} items per call; split the batch"), empty_epoch, []
    out: list = []
    seen: set = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != {"node_id", "vector", "text_sha256"}:
            return _fill_rejection("item_shape", f"items[{i}] must be a dict with exactly the keys 'node_id', 'vector' "
                                   "and 'text_sha256'", "send each item as {node_id, vector, text_sha256}"), empty_epoch, []
        nid, vector, sha = item["node_id"], item["vector"], item["text_sha256"]
        if not isinstance(nid, str):
            return _fill_rejection("node_id_not_str", f"items[{i}].node_id must be a string",
                                   "send every node id as a string"), empty_epoch, []
        if nid == "":
            return _fill_rejection("node_id_empty", f"items[{i}].node_id is the empty string",
                                   "send real node ids"), empty_epoch, []
        if len(nid.encode("utf-8", "surrogatepass")) > USE_REWARD_NODE_ID_MAX_BYTES:
            return _fill_rejection("node_id_too_long", f"items[{i}].node_id exceeds {USE_REWARD_NODE_ID_MAX_BYTES} UTF-8 bytes",
                                   f"node ids are capped at {USE_REWARD_NODE_ID_MAX_BYTES} bytes; send the real id"), empty_epoch, []
        try:
            nid.encode("utf-8")
        except UnicodeEncodeError:
            return _fill_rejection("node_id_not_utf8", f"items[{i}].node_id contains a lone surrogate, which cannot be bound",
                                   "send node ids that are valid text"), empty_epoch, []
        if nid in seen:
            return _fill_rejection("node_id_repeated", f"items[{i}].node_id repeats an earlier item",
                                   "send each node once per call"), empty_epoch, []
        seen.add(nid)
        if not isinstance(sha, str):
            return _fill_rejection("text_sha256_not_str", f"items[{i}].text_sha256 must be a string",
                                   "send the sha256 hex of the text the vector was encoded from"), empty_epoch, []
        if not isinstance(vector, list):
            return _fill_rejection("vector_not_list", f"items[{i}].vector must be a list of numbers",
                                   "send 'vector' as a list"), empty_epoch, []
        if len(vector) != dimension:
            return _fill_rejection("bad_dimension", f"items[{i}].vector must have exactly {dimension} elements",
                                   f"send vectors of the store's dimension ({dimension}); the owner does not trust a client-supplied one"), empty_epoch, []
        for j, x in enumerate(vector):
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                return _fill_rejection("vector_element_type", f"items[{i}].vector[{j}] must be an int or a float (not a bool)",
                                       "send every element as a finite number"), empty_epoch, []
            try:
                f = float(x)
            except OverflowError:
                f = math.inf  # an int too large to be a float: not a finite value
            if not math.isfinite(f):
                return _fill_rejection(
                    "non_finite", f"items[{i}].vector[{j}] is not a finite number (NaN, Infinity or an int too large for a float)",
                    "send finite numbers only"), empty_epoch, []
        out.append((nid, vector, sha))
    return None, dict(epoch), out


def _fill_rejection(token: str, detail: str, remedy: str, reason: str = "invalid_params") -> dict:
    """A typed refusal. `reason` is the closed class (`invalid_params` | `bad_dimension` | `non_finite` |
    `model_mismatch`); the detail BEGINS with a stable machine token naming the exact violation, so every violation is
    its own refusal even inside the `invalid_params` class. Nothing the caller sent is echoed."""
    return _df_rejection(reason, f"{token}: {detail}", remedy)


def _fill_embeddings_param_refusal(params) -> "tuple[dict | None, list]":
    """Validate a `fill_embeddings` request over ALL items; -> (refusal | None, items), where items is the list of
    `(node_id, vector_as_list_of_float)` in call order. A refusal means NOTHING may be written. Check order (the first
    violated wins): (1) params is a dict with exactly the keys {model, items}; (2) model is a str; (3) items is a list,
    non-empty, at most FILL_EMBEDDINGS_MAX_ITEMS; then per item in order: (4) a dict with exactly {node_id, vector};
    (5) node_id: a str, non-empty, at most USE_REWARD_NODE_ID_MAX_BYTES UTF-8 bytes (counted with surrogatepass), no
    lone surrogate; (6) vector: a list of exactly FILL_EMBEDDINGS_DIM elements (`bad_dimension`), each an int or a float
    and NOT a bool (`invalid_params`), each finite after conversion to float (`non_finite`: NaN, +-Infinity, or an int
    too large to be a float). `model_mismatch` needs the store's config and is checked by the handler. Ints are
    normalised to float so the stored text is what the embedder's floats serialise to. Touches no connection."""
    p = "fill_embeddings params"
    if not isinstance(params, dict) or set(params) != {"model", "items"}:
        return _fill_rejection("params_shape", f"{p} must be a dict with exactly the keys 'model' and 'items'",
                               "send exactly {model, items}; the request_id travels on the wire, not in params"), []
    if not isinstance(params["model"], str):
        return _fill_rejection("model_not_str", "'model' must be a string", "send the store's embedding model name as a string"), []
    items = params["items"]
    if not isinstance(items, list):
        return _fill_rejection("items_not_list", f"'items' must be a list, got {type(items).__name__}", "send 'items' as a list"), []
    if not items:
        return _fill_rejection("items_empty", "'items' is empty", "send at least one item"), []
    if len(items) > FILL_EMBEDDINGS_MAX_ITEMS:
        return _fill_rejection("items_too_many", f"'items' has more than {FILL_EMBEDDINGS_MAX_ITEMS} entries",
                               f"send at most {FILL_EMBEDDINGS_MAX_ITEMS} items per call; split the batch"), []
    out: list = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != {"node_id", "vector"}:
            return _fill_rejection("item_shape", f"items[{i}] must be a dict with exactly the keys 'node_id' and 'vector'",
                                   "send each item as {node_id, vector}"), []
        nid, vector = item["node_id"], item["vector"]
        if not isinstance(nid, str):
            return _fill_rejection("node_id_not_str", f"items[{i}].node_id must be a string", "send every node id as a string"), []
        if nid == "":
            return _fill_rejection("node_id_empty", f"items[{i}].node_id is the empty string", "send real node ids"), []
        if len(nid.encode("utf-8", "surrogatepass")) > USE_REWARD_NODE_ID_MAX_BYTES:
            return _fill_rejection("node_id_too_long", f"items[{i}].node_id exceeds {USE_REWARD_NODE_ID_MAX_BYTES} UTF-8 bytes",
                                   f"node ids are capped at {USE_REWARD_NODE_ID_MAX_BYTES} bytes; send the real id"), []
        try:
            nid.encode("utf-8")
        except UnicodeEncodeError:
            return _fill_rejection("node_id_not_utf8", f"items[{i}].node_id contains a lone surrogate, which cannot be bound",
                                   "send node ids that are valid text"), []
        if not isinstance(vector, list):
            return _fill_rejection("vector_not_list", f"items[{i}].vector must be a list of numbers", "send 'vector' as a list"), []
        if len(vector) != FILL_EMBEDDINGS_DIM:
            return _fill_rejection(
                "bad_dimension", f"items[{i}].vector must have exactly {FILL_EMBEDDINGS_DIM} elements",
                f"send vectors of the store's dimension ({FILL_EMBEDDINGS_DIM}); the owner does not trust a client-supplied one",
                reason="bad_dimension"), []
        floats: list = []
        for j, x in enumerate(vector):
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                return _fill_rejection("vector_element_type", f"items[{i}].vector[{j}] must be an int or a float (not a bool)",
                                       "send every element as a finite number"), []
            try:
                f = float(x)
            except OverflowError:
                f = math.inf  # an int too large to be a float: not a finite value
            if not math.isfinite(f):
                return _fill_rejection(
                    "non_finite", f"items[{i}].vector[{j}] is not a finite number (NaN, Infinity or an int too large for a float)",
                    "send finite numbers only; json.dumps emits NaN / Infinity by default, so a client must not pass them",
                    reason="non_finite"), []
            floats.append(f)
        out.append((nid, floats))
    return None, out


def _fill_request_id_refusal(request_id) -> "dict | None":
    """The wire envelope's request_id (the idempotency key): a non-empty str of at most USE_REWARD_REQUEST_ID_MAX_BYTES
    UTF-8 bytes (a uuid4 string fits). A write always carries one on the wire (`engramd_client.write` generates it)."""
    if (not isinstance(request_id, str) or request_id == ""
            or len(request_id.encode("utf-8", "surrogatepass")) > USE_REWARD_REQUEST_ID_MAX_BYTES):
        return _fill_rejection("request_id_invalid", "the write's request_id must be a non-empty string of at most "
                               f"{USE_REWARD_REQUEST_ID_MAX_BYTES} UTF-8 bytes",
                               "send the write through engramd_client.write, which always supplies one")
    return None


def _finish_embedding_regen_param_refusal(params) -> "dict | None":
    """Validate a `finish_embedding_regen` request: exactly {processed, embedded, skipped, failed, embedder_available},
    the four counts non-negative ints (not bools) and `embedder_available` a real bool (not an int). None = valid.
    Touches no connection."""
    keys = ("processed", "embedded", "skipped", "failed")
    if not isinstance(params, dict) or set(params) != set(keys) | {"embedder_available"}:
        return _fill_rejection("params_shape", "finish_embedding_regen params must be a dict with exactly the keys "
                               "'processed', 'embedded', 'skipped', 'failed' and 'embedder_available'",
                               "send exactly the four counts of the pass and the tool's own embedder probe; there is "
                               "no request_id and no path")
    if not isinstance(params["embedder_available"], bool):
        return _fill_rejection("embedder_available_not_bool", "'embedder_available' must be a bool",
                               "send the result of the tool's own `_embedder.is_available()` as true or false")
    for k in keys:
        v = params[k]
        if isinstance(v, bool) or not isinstance(v, int):
            return _fill_rejection("count_not_int", f"'{k}' must be an integer", "send each count as a non-negative int")
        if v < 0:
            return _fill_rejection("count_negative", f"'{k}' is negative", "send each count as a non-negative int")
    return None


def _ensure_setup_wire(response: dict) -> dict:
    """`_handle_ensure_setup` returns the ANSWER itself (a flat dict: state, user_version, ...) or a typed rejection (a
    dict carrying `status`). The method table puts the answer in the `ok` envelope; a rejection passes through as is."""
    if "status" in response:
        return response
    return {"status": "ok", "result": response}


def _method_kind_refusal(method: str, kind) -> "dict | None":
    """Default-deny dispatch gate (8a / 8a-default). None = the method may run."""
    if not isinstance(kind, str) or kind not in METHOD_KINDS:
        return _df_rejection(
            "method_kind_missing",
            f"method {method!r} has no kind: every method must be declared 'read' or 'write'",
            "this is an owner build defect, not a caller error: the method is not client-reachable until it is classified",
        )
    if (kind == "write") != (method in WRITE_METHODS):
        return _df_rejection(
            "method_kind_mismatch",
            f"method {method!r} is declared {kind!r}, which disagrees with the closed write set",
            "owner build defect: update WRITE_METHODS and the kind together",
        )
    return None


def _displaced_rejection(exc) -> dict:
    """The one wire form of a confirmed substrate displacement (used by `_dispatch` and by the in-lock re-check)."""
    return {
        "status": "rejected",
        "reason": "substrate_displaced",
        "detail": str(exc),
        "remedy": exc.remedy,
    }


def _use_reward_busy(detail: str, remedy: "str | None" = None) -> dict:
    """The determinate `busy` refusal: the wait budget ran out BEFORE the write got the lock (or the commit could
    take it), so nothing was committed and the op was rolled back. Not recorded for dedupe: a retry runs.
    Shared by every owner write (`remedy` overrides the use_reward wording for an op with no request_id)."""
    return _df_rejection(
        "busy", f"{detail}; nothing was committed",
        remedy or "retry once with the SAME request_id (nothing was written, so the retry runs fresh)")


LEDGER_DURABLE = "durable"  # engram_core.DURABILITY_DURABLE (a test pins the two): the owner does not import it at start


# A row still `pending`: either the owner stopped, or storing the verdict failed. Say neither one happened for certain.
_NO_VERDICT_RECORDED = ("no read-back verdict was recorded for this write (the owner stopped, or could not store it, "
                        "before recording one)")


# How long one statement of the post-commit read-back on a fresh connection waits for a lock. sqlite's default (5 s)
# outwaits the client deadline; on a timeout the verdict is indeterminate.
LEDGER_READBACK_BUSY_SECONDS = 0.25

# A `busy` answered before a recording op's ledger row could be looked up: an earlier attempt may have committed.
_LEDGER_BUSY_REMEDY = ("retry with the SAME request_id: it is safe either way, and either replays the first outcome "
                       "or runs the op")


def _ledger_unavailable() -> dict:
    """The determinate refusal for a store without the ledger table. Never a fall-back to memory."""
    return _df_rejection(
        "ledger_unavailable", f"the store has no {lg.LEDGER_TABLE} table; nothing was written",
        "the store was most likely swapped or restored under a running owner: restart the owner (its start-up runs "
        "setup when engramd.setup_via_owner is on; with it off, restart the server, which runs setup, then the owner)")


def _ledger_only_allows(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The base allowlist of a recording op that writes nothing in the store but its ledger row (the unblock run)."""
    if trigger_or_view is not None:
        return False
    if action_code == sqlite3.SQLITE_SELECT:
        return True
    return action_code == sqlite3.SQLITE_TRANSACTION and arg1 in ("BEGIN", "COMMIT", "ROLLBACK")


def _write_abort(conn: sqlite3.Connection, guard: "_UseRewardGuard", op: str) -> None:
    """Roll the op's transaction back (the guard's rollback phase is the handler's own)."""
    guard.allow_rollback = True
    try:
        conn.rollback()
    except sqlite3.Error:
        logging.getLogger("engramd_owner").error("%s rollback failed", op, exc_info=True)


def _write_denied(guard: "_UseRewardGuard", shared: str) -> dict:
    """The one wire form of 'the op-scoped authorizer denied a statement' (the whole op was rolled back)."""
    d = guard.denials[0]
    return _df_rejection(
        "write_denied",
        f"the op-scoped authorizer denied a statement (action code {d[0]}, {d[1]!r}, {d[2]!r}); the whole op was rolled back",
        f"owner build defect: the shared {shared} executed a statement outside the closed allowlist")


def _write_sqlite_error(exc: sqlite3.Error, op: str, busy_remedy: "str | None", failed_remedy: str) -> dict:
    """A sqlite3.Error BEFORE the commit: a locked/busy store is the typed determinate `busy` (carrying `_busy` so the
    handler's retry loop retries it); a missing ledger table is `ledger_unavailable`; anything else is
    `<op>_write_failed`. All are rolled back already."""
    if lg.is_table_missing(exc):
        return _ledger_unavailable()
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return {**_use_reward_busy("the store stayed locked by another writer for the whole lock-wait budget", busy_remedy),
                "_busy": True}
    return _df_rejection(f"{op}_write_failed", f"the store write failed ({type(exc).__name__}); the op was rolled back",
                         failed_remedy)


def _use_reward_param_refusal(params) -> "dict | None":
    """Validate a `use_reward` request; None = valid, else the wire rejection. EACH violation has its own
    named reason; nothing the caller sent is echoed. Check order (the first violated wins): (1) shape: not a
    dict, any key outside {node_ids, action, request_id}, or node_ids / action absent; (2) request_id absent;
    (3) node_ids: not a list, empty, longer than USE_REWARD_MAX_IDS, then per element in order: not a str,
    empty, over USE_REWARD_NODE_ID_MAX_BYTES UTF-8 bytes (counted with surrogatepass), a lone surrogate (cannot
    be bound); (4) action: not a str, not in USE_REWARD_ACTIONS; (5) request_id: not a str, empty, over
    USE_REWARD_REQUEST_ID_MAX_BYTES. Touches no connection, so a refused call opens no transaction."""
    if not isinstance(params, dict) or not set(params) <= {"node_ids", "action", "request_id"} or not {"node_ids", "action"} <= set(params):
        return _df_rejection(
            "use_reward_params_shape",
            "use_reward params must be a dict with exactly the keys 'node_ids', 'action' and 'request_id'",
            "send {'node_ids': [<str>, ...], 'action': 'mention', 'request_id': <str>} and no other key (no alpha, no value, no path)",
        )
    if "request_id" not in params:
        return _df_rejection("use_reward_request_id_missing", "'request_id' is missing", "send a client-generated request_id")
    node_ids, action, request_id = params["node_ids"], params["action"], params["request_id"]
    if not isinstance(node_ids, list):
        return _df_rejection("use_reward_node_ids_not_list", f"'node_ids' must be a list, got {type(node_ids).__name__}", "send 'node_ids' as a list of strings")
    if not node_ids:
        return _df_rejection("use_reward_node_ids_empty", "'node_ids' is empty", "send at least one node id")
    if len(node_ids) > USE_REWARD_MAX_IDS:
        return _df_rejection(
            "use_reward_node_ids_too_many", f"'node_ids' has more than {USE_REWARD_MAX_IDS} entries",
            f"send at most {USE_REWARD_MAX_IDS} ids per call; split the batch")
    for i, nid in enumerate(node_ids):
        if not isinstance(nid, str):
            return _df_rejection("use_reward_node_id_not_str", f"node_ids[{i}] must be a string, got {type(nid).__name__}", "send every node id as a string")
        if nid == "":
            return _df_rejection("use_reward_node_id_empty", f"node_ids[{i}] is the empty string", "send real node ids")
        if len(nid.encode("utf-8", "surrogatepass")) > USE_REWARD_NODE_ID_MAX_BYTES:
            return _df_rejection(
                "use_reward_node_id_too_long", f"node_ids[{i}] exceeds {USE_REWARD_NODE_ID_MAX_BYTES} UTF-8 bytes",
                f"node ids are capped at {USE_REWARD_NODE_ID_MAX_BYTES} bytes; send the real id")
        try:
            nid.encode("utf-8")
        except UnicodeEncodeError:
            return _df_rejection(
                "use_reward_node_id_not_utf8", f"node_ids[{i}] contains a lone surrogate, which cannot be bound as a SQL parameter",
                "send node ids that are valid text")
    if not isinstance(action, str):
        return _df_rejection("use_reward_action_not_str", f"'action' must be a string, got {type(action).__name__}", "send 'action' as a string")
    if action not in USE_REWARD_ACTIONS:
        return _df_rejection(
            "use_reward_action_unknown", "'action' is not in the closed action set",
            f"supported actions: {', '.join(sorted(USE_REWARD_ACTIONS))}")
    if not isinstance(request_id, str):
        return _df_rejection("use_reward_request_id_not_str", f"'request_id' must be a string, got {type(request_id).__name__}", "send a client-generated request_id string")
    if request_id == "":
        return _df_rejection("use_reward_request_id_empty", "'request_id' is the empty string", "send a non-empty client-generated request_id")
    if len(request_id.encode("utf-8", "surrogatepass")) > USE_REWARD_REQUEST_ID_MAX_BYTES:
        return _df_rejection(
            "use_reward_request_id_too_long", f"'request_id' exceeds {USE_REWARD_REQUEST_ID_MAX_BYTES} UTF-8 bytes",
            f"request ids are capped at {USE_REWARD_REQUEST_ID_MAX_BYTES} bytes; a uuid4 string fits")
    return None


# ---------------------------------------------------------------------------
# #4234 (part of #3740): per-day read-lock wait counters.
#
# The owner serialises client reads on `_client_read_lock`; seats deciding whether to route
# lesson-tripwire reads through the owner pay that cost only when reads actually queue. These
# counters measure how often they do, per request family, in a bounded per-UTC-day rollup
# (`lockwait-YYYY-MM-DD.json` in the run dir) read by tools/engramd_lockwait_report.py.
#
# Zero cost on the reply path: the request thread only increments a handful of in-memory
# integers under a tiny private lock. The file is written by a background daemon thread (at
# most once a minute) and on stop(); never by a request thread.
# ---------------------------------------------------------------------------

#: A read that waited longer than this many ms in the acquire is a "waited read".
LOCKWAIT_WAITED_THRESHOLD_MS = 1.0
#: Fixed upper edges (ms) of the waited-read histogram; a value goes in the first bucket whose edge is >= it.
LOCKWAIT_BUCKET_EDGES_MS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, math.inf)
#: Seconds between background flushes of the rollup file.
LOCKWAIT_FLUSH_INTERVAL_S = 60.0

# #5100 slice 3: the snapshot publish thread. The thread wakes every PUBLISH_TICK_S; a publish caused by a new
# checkpoint header (or the retry of a failed first publish) waits until PUBLISH_MIN_GAP_S after the last build of
# any kind (a fixed gap, no config field; the start publish and the interval publish are never delayed by it); the
# build holds `_owner_lock` only while it reads the store and waits at most PUBLISH_LOCK_BUDGET_S for it;
# PUBLISH_BUILD_DEADLINE_S runs from the start of the build (lock wait included) and cuts off the stats read and the
# store read, not the file steps; `stop()` waits at most PUBLISH_JOIN_TIMEOUT_S for the thread, and then, only when
# the thread did not end, at most PUBLISH_STUCK_LOCK_WAIT_S for the lock. All are read at call time
# through instance attributes, so a test can shrink them.
PUBLISH_TICK_S = 60.0
PUBLISH_MIN_GAP_S = 300.0
PUBLISH_LOCK_BUDGET_S = 5.0
PUBLISH_BUILD_DEADLINE_S = 120.0
PUBLISH_JOIN_TIMEOUT_S = 30.0
PUBLISH_STUCK_LOCK_WAIT_S = 5.0  # after a join timeout, how long _cleanup waits for `_owner_lock` before parking
PUBLISH_LOG_WINDOW_S = 60
PUBLISH_LOG_MAX_KEYS = 32
LOCKWAIT_SCHEMA = 1
LOCKWAIT_OTHER_FAMILY = "other"
#: The fixed site-file -> family table. Any file not listed maps to its stem with `-` replaced by `_`.
LOCKWAIT_FAMILY_BY_FILE = {
    "engram-lesson-tripwire-hook.py": "tripwire",
    "engram-surface-hook.py": "surface",
    "engram-session-start-hook.py": "session_start",
    "engram_idf.py": "idf",
}


def _lockwait_edge_key(edge) -> str:
    return "inf" if edge == math.inf else str(int(edge))


LOCKWAIT_EDGE_KEYS = tuple(_lockwait_edge_key(e) for e in LOCKWAIT_BUCKET_EDGES_MS)


def lockwait_family_for_sites(sites) -> str:
    """The family of one template from its `sites` (`path:function` strings): each site's file basename
    mapped through LOCKWAIT_FAMILY_BY_FILE (else the stem, `-` -> `_`); several distinct families
    are joined with `+` in sorted order, never guessed between."""
    families = set()
    for site in sites:
        path = str(site).rsplit(":", 1)[0].replace("\\", "/")
        base = path.rsplit("/", 1)[-1]
        family = LOCKWAIT_FAMILY_BY_FILE.get(base)
        if family is None:
            family = os.path.splitext(base)[0].replace("-", "_")
        if family:
            families.add(family)
    return "+".join(sorted(families)) if families else LOCKWAIT_OTHER_FAMILY


def lockwait_family_map(templates) -> "dict[str, str]":
    """template key (sha256 of the SQL) -> family, from the committed template entries."""
    out: dict = {}
    for entry in templates or ():
        if not isinstance(entry, dict):
            continue
        key, sites = entry.get("key"), entry.get("sites")
        if isinstance(key, str) and isinstance(sites, list):
            out[key] = lockwait_family_for_sites(sites)
    return out


def lockwait_family_for_sql(family_map, sql) -> str:
    """The family of a `read` request: map[template_key(sql)], else `other` (unknown SQL, non-str,
    unencodable, or no map)."""
    if not family_map or not isinstance(sql, str):
        return LOCKWAIT_OTHER_FAMILY
    try:
        key = rr.template_key(sql)
    except UnicodeEncodeError:
        return LOCKWAIT_OTHER_FAMILY
    return family_map.get(key, LOCKWAIT_OTHER_FAMILY)


def lockwait_bucket_index(wait_ms: float) -> int:
    """Index of the first bucket whose upper edge is >= wait_ms."""
    return bisect.bisect_left(LOCKWAIT_BUCKET_EDGES_MS, wait_ms)


def lockwait_p95(counts):
    """Upper edge of the bucket holding the 95th percentile (nearest-rank, ceil(0.95 n)) of the
    waited reads in `counts` (one count per bucket); None when there are none."""
    n = sum(counts)
    if n <= 0:
        return None
    rank = (95 * n + 99) // 100
    running = 0
    for edge, count in zip(LOCKWAIT_BUCKET_EDGES_MS, counts):
        running += count
        if running >= rank:
            return edge
    return LOCKWAIT_BUCKET_EDGES_MS[-1]


def _lockwait_utc_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _lockwait_new_family() -> dict:
    return {"reads": 0, "waited_reads": 0, "wait_ms_sum": 0.0, "timed_out": 0, "no_time_before_acquire": 0,
            "hist": [0] * len(LOCKWAIT_BUCKET_EDGES_MS)}


def _lockwait_p95_for_doc(p95) -> object:
    """JSON has no Infinity: the +inf bucket's edge is the string "inf"; a finite edge is an integer."""
    return None if p95 is None else ("inf" if p95 == math.inf else int(p95))


def _lockwait_family_to_doc(fam: dict) -> dict:
    p95 = lockwait_p95(fam["hist"])
    return {
        "reads": fam["reads"], "waited_reads": fam["waited_reads"], "wait_ms_sum": round(fam["wait_ms_sum"], 3),
        "timed_out": fam["timed_out"], "no_time_before_acquire": fam["no_time_before_acquire"],
        "wait_hist": dict(zip(LOCKWAIT_EDGE_KEYS, fam["hist"])),
        "wait_ms_p95": _lockwait_p95_for_doc(p95),
    }


def _lockwait_family_from_doc(doc) -> dict:
    """Parse one family out of a rollup file; raises ValueError on any shape problem."""
    if not isinstance(doc, dict):
        raise ValueError("family entry is not an object")
    fam = _lockwait_new_family()
    for name in ("reads", "waited_reads", "timed_out", "no_time_before_acquire"):
        value = doc.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{name} is not a non-negative integer")
        fam[name] = value
    total = doc.get("wait_ms_sum")
    if not isinstance(total, (int, float)) or isinstance(total, bool) or total < 0:
        raise ValueError("wait_ms_sum is not a non-negative number")
    fam["wait_ms_sum"] = float(total)
    hist = doc.get("wait_hist")
    if not isinstance(hist, dict) or set(hist) != set(LOCKWAIT_EDGE_KEYS):
        raise ValueError("wait_hist does not carry exactly the fixed bucket edges")
    for i, key in enumerate(LOCKWAIT_EDGE_KEYS):
        value = hist[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("wait_hist holds a non-integer count")
        fam["hist"][i] = value
    return fam


class _LockwaitCounters:
    """Per-UTC-day, per-family read-lock wait counters and their rollup file (#4234).

    `record()` is the only method a request thread calls: it takes the private `_lock` (never
    `_client_read_lock` or `_owner_lock`) and bumps integers. Everything that touches the file
    (`flush`, the baseline merge) runs on the background thread or in stop()."""

    def __init__(self, run_dir) -> None:
        self._run_dir = Path(run_dir)
        self._family_map: dict = {}
        self._lock = threading.Lock()        # guards _days / _baselined only
        self._flush_lock = threading.Lock()  # serialises flushes (thread vs stop)
        self._days: dict = {}                # "YYYY-MM-DD" -> {family: counters}
        self._baselined: set = set()
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None
        self._log = logging.getLogger("engramd_owner")

    # -- request thread ---------------------------------------------------

    def set_family_map(self, family_map) -> None:
        self._family_map = dict(family_map or {})

    def family_for_sql(self, sql) -> str:
        return lockwait_family_for_sql(self._family_map, sql)

    def record(self, family: str, outcome: str, wait_ms: float = 0.0) -> None:
        """outcome: 'acquired' | 'timed_out' | 'no_time'. The histogram and `wait_ms_sum` cover
        waited reads only (wait_ms > LOCKWAIT_WAITED_THRESHOLD_MS)."""
        day = _lockwait_utc_date()
        with self._lock:
            fams = self._days.setdefault(day, {})
            fam = fams.get(family)
            if fam is None:
                fam = fams[family] = _lockwait_new_family()
            if outcome == "no_time":
                fam["no_time_before_acquire"] += 1
                return
            fam["reads"] += 1
            if outcome == "timed_out":
                fam["timed_out"] += 1
            if wait_ms > LOCKWAIT_WAITED_THRESHOLD_MS:
                fam["waited_reads"] += 1
                fam["wait_ms_sum"] += wait_ms
                fam["hist"][lockwait_bucket_index(wait_ms)] += 1

    # -- background thread / stop() ----------------------------------------

    def start(self, interval: float) -> None:
        """Merge today's existing file (so a corrupt one is set aside at start), then start the
        daemon flush thread. Never raises."""
        try:
            self._baseline(_lockwait_utc_date())
        except Exception as exc:  # noqa: BLE001 -- a rollup problem never stops the owner
            self._log.warning("lockwait baseline failed (%s: %s); counting from zero", type(exc).__name__, exc)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(interval,), name="engramd-lockwait-flush", daemon=True)
        self._thread.start()

    def _loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            self._flush_quietly()

    def stop(self) -> None:
        """Stop the flush thread and write a final flush. Never raises."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=10.0)
        self._flush_quietly()
        # A record arriving after this final flush is dropped on purpose: these are rate counters, and
        # one lost increment at shutdown is not worth an extra flush.

    def _flush_quietly(self) -> None:
        try:
            self.flush()
        except Exception as exc:  # noqa: BLE001
            self._log.warning("lockwait flush failed (%s: %s)", type(exc).__name__, exc)

    def _path(self, day: str) -> Path:
        return self._run_dir / f"lockwait-{day}.json"

    def _read_existing(self, day: str) -> "dict | None":
        """The parsed families of an existing valid file for `day`, or None (absent). A file that does
        not parse, has another schema or other bucket edges is renamed aside (`.corrupt-<ts>`) and
        None is returned: counting starts at zero."""
        path = self._path(day)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._log.warning("lockwait file %s unreadable (%s); counting from zero", path, exc)
            return None
        try:
            doc = json.loads(text)
            if not isinstance(doc, dict) or doc.get("schema") != LOCKWAIT_SCHEMA:
                raise ValueError("schema is not %d" % LOCKWAIT_SCHEMA)
            if doc.get("bucket_edges_ms") != [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, "inf"]:
                raise ValueError("other bucket edges")
            families = doc.get("families")
            if not isinstance(families, dict):
                raise ValueError("families is not an object")
            return {name: _lockwait_family_from_doc(entry) for name, entry in families.items()}
        except ValueError as exc:  # json.JSONDecodeError is a ValueError
            aside = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
            try:
                os.replace(path, aside)
            except OSError as rename_exc:
                self._log.warning("lockwait file %s is unusable (%s) and could not be set aside (%s)", path, exc, rename_exc)
                return None
            self._log.warning("lockwait file %s is unusable (%s); renamed to %s, counting from zero", path, exc, aside.name)
            return None

    def _baseline(self, day: str) -> None:
        """Merge by addition the file already on disk for `day` into memory (once per day)."""
        with self._lock:
            if day in self._baselined:
                return
        existing = self._read_existing(day)
        with self._lock:
            if day in self._baselined:
                return
            self._baselined.add(day)
            if existing:
                fams = self._days.setdefault(day, {})
                for name, old in existing.items():
                    fam = fams.get(name)
                    if fam is None:
                        fams[name] = old
                        continue
                    for key in ("reads", "waited_reads", "timed_out", "no_time_before_acquire", "wait_ms_sum"):
                        fam[key] += old[key]
                    fam["hist"] = [a + b for a, b in zip(fam["hist"], old["hist"])]

    def flush(self) -> None:
        """Write every date held in memory (atomic replace, mode 0600); drop a past date once its
        file is written. Runs on the flush thread / stop(), never on a request thread."""
        with self._flush_lock:
            with self._lock:
                days = list(self._days)
            for day in days:
                self._baseline(day)
            today = _lockwait_utc_date()
            # The snapshot copy holds the counters' private lock briefly: the one point where the flush
            # thread can make a request thread wait. Bounded: O(families x buckets).
            with self._lock:
                snapshot = {day: {name: {**fam, "hist": list(fam["hist"])} for name, fam in fams.items()}
                            for day, fams in self._days.items()}
            for day, fams in sorted(snapshot.items()):
                if not fams:
                    continue
                self._write_day(day, fams)
                if day < today:
                    with self._lock:
                        if self._days.get(day) == fams:  # unchanged since the snapshot
                            del self._days[day]
                            self._baselined.discard(day)

    def _write_day(self, day: str, fams: dict) -> None:
        doc = {
            "schema": LOCKWAIT_SCHEMA,
            "date": day,
            "bucket_edges_ms": [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, "inf"],
            "families": {name: _lockwait_family_to_doc(fam) for name, fam in sorted(fams.items())},
        }
        fd, tmp = tempfile.mkstemp(prefix=f".lockwait-{day}.", suffix=".tmp", dir=str(self._run_dir))  # mode 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path(day))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _load_lockwait_family_map() -> dict:
    """key -> family from the committed template file. The loaded `rr.Registry` keeps only key -> sql
    (`sites` is build-time provenance it drops), so the file is read again here, located the same
    way `_load_read_registry` locates it. Any problem -> {} (every read then counts under `other`)."""
    path = _find_read_templates_path()
    if path is None:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return lockwait_family_map(data.get("templates", []))
    except (OSError, ValueError, AttributeError) as exc:
        logging.getLogger("engramd_owner").warning(
            "lockwait family map unavailable (%s: %s); reads count under %r", type(exc).__name__, exc,
            LOCKWAIT_OTHER_FAMILY)
        return {}


class EngramdOwner:
    """The owner process skeleton -- one per seat, sole PROCESS holding
    `knowledge.db` open within this build's scope (handshake + `ping` +
    `snapshot()` only). Per Mira's revision-5 ruling
    (docs/internal/2652-security-slice-design.md SS3.1), this process holds TWO
    connections against that one store, never one: `_owner_conn`
    (permissive, owner-internal -- serves `snapshot()`) and
    `_client_read_conn` (the permanently restrictive floor -- see the
    module docstring's "Two connections" section for the full reasoning;
    nothing in this build's `_dispatch()` reaches the latter yet). See
    the module docstring for the full design context and what is
    deliberately not built yet."""

    def __init__(
        self,
        engram_home: str | Path | None = None,
        *,
        request_deadline: float = DEFAULT_REQUEST_DEADLINE,
        snapshot_request_deadline: float = SNAPSHOT_REQUEST_DEADLINE,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        accept_poll_interval: float = ACCEPT_POLL_INTERVAL,
        contract_version: str = ec.CONTRACT_VERSION,
        idle_worker_cap: int = IDLE_WORKER_CAP,
        idle_worker_timeout: float = IDLE_WORKER_TIMEOUT,
        listen_backlog: int = OWNER_LISTEN_BACKLOG,
    ) -> None:
        self.engram_home = _resolve_engram_home(engram_home)
        # The socket's parent directory (self.socket_path.parent) is the
        # `run/` directory this unit hardens -- see start()'s directory
        # setup below (#3194).
        self.socket_path = ec.socket_path_for_home(self.engram_home)
        self.pid_path = ec.pid_path_for_home(self.engram_home)
        self.store_path = self.engram_home / DEFAULT_STORE_NAME
        self.request_deadline = request_deadline
        # snapshot()'s own, larger, named budget (#3194 round 2) -- a plain
        # instance attribute, not read-once-at-construction-time-only, so a
        # test can mutate it between calls (see
        # tests/test_engramd_owner.py Test 19's lock-release proof, which
        # widens this for its follow-up snapshot rather than constructing a
        # second owner). See the module docstring's "Per-request deadline,
        # round 2" section for the full mechanism.
        self.snapshot_request_deadline = snapshot_request_deadline
        self.max_request_bytes = max_request_bytes
        self.accept_poll_interval = accept_poll_interval
        self.contract_version = contract_version
        # #5318: which build this process was started from. Filled ONCE by start(); `ping` reports it.
        self._build_identity: dict = {}
        self.idle_worker_cap = idle_worker_cap
        self.idle_worker_timeout = idle_worker_timeout
        # A plain attribute so a test can use a tiny backlog to hit "backlog full" (#3680).
        self.listen_backlog = listen_backlog
        # Handler hand-off (#3678): `_idle` counts handlers waiting on `_jobs`. Both are
        # changed only under `_handoff_lock`, so a handler retiring on its idle timeout and
        # the accept loop handing it a connection cannot strand that connection.
        self._handoff_lock = threading.Lock()
        self._idle = 0
        # #5579: connections handed to a handler and not yet done; changed only under `_handoff_lock`.
        self._busy = 0
        self._jobs: "queue.SimpleQueue" = queue.SimpleQueue()
        self._worker_seq = itertools.count(1)
        # Peer-refusal log limiter (#3845): peer uid -> [window_start, suppressed].
        self._peer_refusal_limiter = _KeyedRateLimiter()
        self._peer_refusal_log = self._peer_refusal_limiter.table
        # Failed-request log limiter (#4271): the same class, keyed (route, cause).
        self._request_failure_limiter = _KeyedRateLimiter()
        self._request_failure_log = self._request_failure_limiter.table
        # Slow-request limiter (#4271): its OWN table, so slow keys cannot evict a failure key (the table
        # drops its oldest key at the cap) and a failure's suppressed count is never lost to them.
        self._slow_request_limiter = _KeyedRateLimiter()
        # The request's phase marks (#4271): one per worker thread, set and cleared by `_handle_connection`.
        self._req_local = threading.local()
        # Refusal drains in flight (#3845); the lock is never held across I/O.
        self._refusal_drains_lock = threading.Lock()
        self._refusal_drains = 0

        self._server: socket.socket | None = None
        # Owner-internal connection (was `_store_conn` in U3) -- serves
        # snapshot() and any future owner-internal operation. Client SQL
        # never dispatches onto it.
        self._owner_conn: sqlite3.Connection | None = None
        # The permanently-restrictive client-read connection. Opened
        # alongside `_owner_conn` in start(), against the same
        # store_path. No operation in this build dispatches client SQL
        # onto it yet -- see the module docstring.
        self._client_read_conn: sqlite3.Connection | None = None
        # The structurally-isolated object a future client-facing read
        # would call through (test 22) -- holds ONLY `_client_read_conn`.
        # Constructed in start(), once that connection exists; None
        # before start() / after stop(), mirroring the connection
        # attributes' own None-until-started lifecycle.
        self._client_read_gate: _ClientReadGate | None = None
        # Guards BOTH connections' lifecycle -- was `_store_lock` in U3,
        # renamed because it now protects two connections, not one (see
        # _cleanup() and _handle_snapshot() below; folds #3152 item 1 for
        # both).
        self._owner_lock = threading.Lock()
        # Serialises `read` on the ONE shared `_client_read_conn` (U4d). The
        # gate arms a per-call progress_handler on that connection and clears
        # it in a `finally`; two request threads interleaving would clear each
        # other's deadline mid-statement. Deliberately separate from
        # `_owner_lock`: a long snapshot holds that one, and a read must not
        # queue behind it (nor may a read ever take the owner-internal path).
        self._client_read_lock = threading.Lock()
        # #5297 (S-3a, U4): the two dedicated connections the TOOL-read methods run their bodies on, `_ToolReadLane`
        # each, opened LAZILY on a lane's first use (a seat that never turns a flag on never pays for them), as
        # `check_same_thread=False`. They are their own objects: never `_owner_conn` (the permissive owner-internal
        # connection: a body must not hold a handle that can write) and never `_client_read_conn` (its authorizer
        # floor denies the dynamic SQL the bodies issue; `query_only` plus the lender's checks are the guard here,
        # per design decision D2). A lane's `lent` is the `LentConnection.for_read` over its `conn`:
        # `PRAGMA query_only=ON` + a read authorizer allowlist + the verb check, so a write is refused at the
        # statement. The lane locks are deliberately separate from `_client_read_lock` and `_owner_lock`.
        self._light = _ToolReadLane("light")  # calls a row of MEASURED_LIGHT covers
        self._heavy = _ToolReadLane("heavy")  # every other tool read
        # A light body that held its lock over LIGHT_HOLD_MAX_S: the count per tool (in the ping reply) and the
        # limiter of the warning. `_hold_clock` is an instance attribute so a test drives it.
        self._hold_clock = time.monotonic
        self._slow_light_holds: dict = {}
        self._slow_light_lock = threading.Lock()
        self._slow_light_log_limiter = _KeyedRateLimiter()
        # #4234: per-day read-lock wait counters; the file I/O happens on a background thread, never here.
        self._lockwait = _LockwaitCounters(self.socket_path.parent)
        self._lockwait_log_failed = False
        # #5100 slice 3: the publish thread's state. `_publish_stop` is set FIRST by stop(); `_publish_clock` is the
        # tick's clock (a test drives it); the `_pub_*` fields are touched only by the publish thread (or a test
        # calling `_publish_tick` directly, with no thread running).
        self._publish_cfg = None  # the config the thread ticks on (the shared one, else the own view's)
        self._publish_plan = None  # #5100 slice 5: what the seat publishes (engram_snapshot_views.PublishPlan)
        self._publish_thread: "threading.Thread | None" = None
        self._publish_stop = threading.Event()
        self._publish_stuck = False
        self._publish_stuck_conns_closed = False  # after a join timeout the lock was free: main() says so
        self._publish_build_mutex = threading.Lock()  # one build at a time; never taken under `_owner_lock`
        self._pub_lock_held_ms = 0  # how long the last build held `_owner_lock` (for the attempt's log line)
        self._publish_clock = time.monotonic
        self._publish_lock_budget_s = PUBLISH_LOCK_BUDGET_S
        self._publish_build_deadline_s = PUBLISH_BUILD_DEADLINE_S
        self._publish_join_timeout_s = PUBLISH_JOIN_TIMEOUT_S
        self._publish_stuck_lock_wait_s = PUBLISH_STUCK_LOCK_WAIT_S
        self._publish_wait_s = PUBLISH_TICK_S
        self._publish_log_limiter = _KeyedRateLimiter()
        self._publish_log_path = self.engram_home / "session_log.md"
        self._pub_last_ok = None  # clock value (read AFTER the build) when the last SUCCESSFUL publish ended
        self._pub_last_attempt = None  # clock value (read AFTER the build) when the last build that ran ended
        # the views (by name) that failed in the last build that ran: the next attempt is a retry of THESE ONLY; a view
        # that succeeded is next built at its own trigger (start, interval, checkpoint header), never at the retry
        self._pub_failed_views: "set[str]" = set()
        self._pub_build_failed: "set[str]" = set()  # `_publish_build`'s second result: the views it attempted that failed
        self._pub_log_sig = None  # (size, mtime_ns) of session_log.md when it was last parsed
        self._pub_ckpt_seen = None  # the latest checkpoint header timestamp seen
        self._pub_ckpt_published = None  # the header timestamp the last successful publish was built for
        self._shutdown = threading.Event()
        self._bound_socket = False
        # #4068: set as the first thing start() does and never reset: one object, one lifetime.
        self._start_called = False
        # #4282: a SIGTERM/SIGINT that arrives while start() runs is only RECORDED (_handle_signal), and
        # start() runs stop() itself once it has finished; see start().
        self._starting = False
        self._stop_requested = threading.Event()
        # #3882: the fd of the store-maintenance flock, held from start() to the end of _cleanup().
        self._maint_lock_fd: int | None = None
        self._accept_thread: threading.Thread | None = None
        # #5579: the wake-up pair and the selector of the accept loop, made just before its thread starts.
        self._wake_r: "socket.socket | None" = None
        self._wake_w: "socket.socket | None" = None
        self._selector: "selectors.BaseSelector | None" = None
        # #5579: ids of the threads that are inside stop() now.
        self._stopping_threads: set = set()
        # #3194 round 5: bounds concurrent finalize (fsync + os.replace)
        # work across every snapshot() call this owner serves -- shared
        # for this owner's whole lifetime, unlike _FinalizeOutcome (which
        # is per-call). See SNAPSHOT_FINALIZE_SLOTS's own comment and
        # _handle_snapshot()'s docstring for the full protocol.
        self._finalize_slots = threading.BoundedSemaphore(SNAPSHOT_FINALIZE_SLOTS)
        # #3240 item 2: set once engram_walguard.assert_not_displaced has
        # confirmed this owner's -wal/-shm fds are displaced. From then on
        # _cleanup() must NOT .close() either connection (a clean close of
        # a stale holder checkpoints an orphan WAL over data other
        # connections have since written -- see engram_walguard's docs).
        self._displaced = False
        # Method table: every KNOWN method. _dispatch() guards each one not
        # in NO_STORE_METHODS, so registering a method here is all a new
        # store-touching operation needs to be displacement-guarded.
        # Entries late-bind through `self` (lambda) rather than capturing
        # bound methods, so a replaced `self._handle_snapshot` (tests do
        # this) is still what gets called.
        self._methods = {
            "ping": lambda params, deadline: self._handle_ping(params, deadline),
            "snapshot": lambda params, deadline: self._handle_snapshot(params, deadline),
            "read": lambda params, deadline: self._handle_read(params, deadline),
            "df": lambda params, deadline: self._handle_df(params, deadline),
            "chain": lambda params, deadline: self._handle_chain(params, deadline),
            "confidence_by_type": lambda params, deadline: self._handle_confidence_by_type(params, deadline),
            # #2652 row 43: the health exam's schema-version check. Guarded like every method not in NO_STORE_METHODS.
            "user_version": lambda params, deadline: self._handle_user_version(params, deadline),
            # #5098 (ledger row 84): the config-missing refusal's classification. Guarded like every method not in NO_STORE_METHODS.
            "store_class": lambda params, deadline: self._handle_store_class(params, deadline),
            "use_reward": lambda params, deadline: self._handle_use_reward(params, deadline),
            "advance_moment_cursor": lambda params, deadline: self._handle_advance_moment_cursor(params, deadline),
            # #3879. `fill_embeddings` is in WIRE_REQUEST_ID_METHODS: `_dispatch` passes it the envelope's request_id.
            "fill_embeddings": lambda params, deadline, request_id=None: self._handle_fill_embeddings(params, deadline, request_id),
            "finish_embedding_regen": lambda params, deadline: self._handle_finish_embedding_regen(params, deadline),
            # #4651 part A. In WIRE_REQUEST_ID_METHODS: `_dispatch` passes it the envelope's request_id.
            PUBLISH_PREPARED_EMBEDDINGS: lambda params, deadline, request_id=None: self._handle_publish_prepared_embeddings(params, deadline, request_id),
            # #4421: the unblock run. start/end are in WIRE_REQUEST_ID_METHODS (the envelope's request_id is their idempotency key).
            "cascade_unblock_start": lambda params, deadline, request_id=None: self._handle_cascade_unblock_start(params, deadline, request_id),
            "cascade_unblock_end": lambda params, deadline, request_id=None: self._handle_cascade_unblock_end(params, deadline, request_id),
            "cascade_unblock_get": lambda params, deadline: self._handle_cascade_unblock_get(params, deadline),
            # #5473: the pending count of an active run, for a refused derive the server ran under its own session.
            "cascade_unblock_pending_count": lambda params, deadline: self._handle_cascade_unblock_pending_count(params, deadline),
            # S-2 PR2 (#2652): the server's ask when `engramd.setup_via_owner` is ON. Guarded like every method not in NO_STORE_METHODS.
            "ensure_setup": lambda params, deadline: _ensure_setup_wire(self._handle_ensure_setup(params, deadline)),
        }
        # Every method carries a kind (8a). Kept ALONGSIDE `_methods` (tests replace handlers there). A method in
        # `_methods` with no entry here is default-deny at dispatch (8a-default), never treated as a read.
        # `snapshot` is `read`: it copies the store out and never writes into it.
        self._method_kinds = {
            "ping": "read", "snapshot": "read", "read": "read", "df": "read", "chain": "read",
            "confidence_by_type": "read", "user_version": "read", "store_class": "read", "use_reward": "write", "advance_moment_cursor": "write",
            "fill_embeddings": "write", "finish_embedding_regen": "write", PUBLISH_PREPARED_EMBEDDINGS: "write",
            "cascade_unblock_start": "write", "cascade_unblock_end": "write", "cascade_unblock_get": "read",
            "cascade_unblock_pending_count": "read",
            "ensure_setup": "write",
        }
        # #5297 (S-3a), #5438 (S-3b): the tool-read methods. Each is a `read`, and none is in NO_STORE_METHODS, so the
        # displacement guard in `_dispatch` covers them. Late-bound through `self`, like every entry above.
        for _tool_name in TOOL_READ_METHODS:
            self._methods[_tool_name] = (
                lambda params, deadline, _name=_tool_name: self._handle_tool_read(_name, params, deadline))
            self._method_kinds[_tool_name] = "read"
        # #5473: the owner's own reads (not tools). Each is a `read`, in no write set and no ledger set, guarded by the
        # displacement self-check like the tool reads.
        for _tool_name in sorted(INTERNAL_READ_METHODS):
            self._methods[_tool_name] = (
                lambda params, deadline, _name=_tool_name: self._handle_tool_read(_name, params, deadline))
            self._method_kinds[_tool_name] = "read"
        # #5437: the in-place-update and edge tools. Each is a `write`; `_tool_post_commit_lock` serialises what
        # runs after their commits (rebuilds and the enactment reset, with the reply's store reads). A call with
        # nothing to run does not take it, and no call waits for it without a limit.
        self._tool_post_commit_lock = threading.Lock()
        for _tool_name in sorted(lg.TOOL_WRITE_OPS | lg.FOCUS_WRITE_OPS | lg.CREATE_WRITE_OPS):
            self._methods[_tool_name] = (
                lambda params, deadline, _name=_tool_name: self._handle_tool_write(_name, params, deadline))
            self._method_kinds[_tool_name] = "write"
        # #4421: the unblock run. `_unblock_lock` serialises every read-modify-write of the run file (taken BEFORE
        # `_owner_lock` by the two writes, never after it). `_unblock_now` is an instance attribute so a test drives
        # the clock.
        self._unblock_lock = threading.Lock()
        # #5298: when the ledger's age prune is next due (time.monotonic()).
        self._ledger_prune_due = 0.0
        self._unblock_now = lambda: datetime.now(timezone.utc)
        # The vec mirror's capability, probed ONCE per owner connection on the first fill: None = not tried yet,
        # False = this process cannot load vec0 (so every fill acks `vec_mirrored: false`), else the serializer.
        self._fill_vec_state = None
        self._shadow_tables_marked = False

    # -- lifecycle ------------------------------------------------------

    def start(self, *, install_signal_handlers: bool = True) -> None:
        """Bind the socket, open the store, and begin serving in a background thread. Returns once the
        accept loop is running. The ordered refusals and their exceptions are documented on
        `_start_inner`. #3882: the first thing past the pure refusals is the store-maintenance lock,
        held for this owner's whole lifetime; a start that fails after taking it releases it on the way
        out, and `stop()` releases it after both connections are closed. A start that fails AFTER the store
        connections are open closes them first (through `_cleanup()`, the same path `stop()` takes: it only
        removes a socket this owner bound and a pidfile that does not name another process) and only then
        releases the lock: the lock is never released while an owner connection is open. A failure before any
        connection exists just releases, as before.

        #4282: with `install_signal_handlers=True` the SIGTERM/SIGINT handlers go in FIRST, before the lock
        file, the bind or the pidfile exist, and defer: a signal that arrives before start() returns is only
        recorded, and start() then runs stop() once, so the owner comes up and goes down cleanly instead of
        stop() racing a half-started owner. `main()` checks `_stop_requested` and does not announce a
        listening owner in that case. A signal recorded during a start that then FAILS is dropped: the
        process leaves through the refusal path with that refusal's exit code, the previous handlers
        restored. The trade, stated: a signal that lands during a failed start's CLEANUP is also only
        recorded, so that cleanup cannot be interrupted by SIGTERM/SIGINT; a cleanup that hangs (for
        example on `_owner_lock`, held across an in-flight snapshot's backup) needs SIGKILL, which
        leaves the socket behind. A bounded lock wait would avoid that at the cost of the
        never-close-under-a-backup guarantee, so it is not taken."""
        # #4068: one object, one lifetime. FIRST, before any other work, and never reset, so a start() that
        # raised partway still counts and a second call is refused having touched nothing.
        if self._start_called:
            raise OwnerRestartRefused(
                "start() was already called on this EngramdOwner object (it finished, was stopped, or "
                "failed); an owner object has one lifetime. Build a new EngramdOwner to start again"
            )
        self._start_called = True
        # #5318: read before anything else start() does, from the manifest beside THIS file only. A rebuild of the
        # tree later must not change what this process reports, so it is never re-read.
        self._build_identity = engram_build_identity.read_manifest_identity(Path(__file__).resolve().parent)
        # #4282: the DEFERRING handler goes in before the first externally visible artifact (the maintenance
        # lock file, the bind, the pidfile), so there is no window in which a signal takes the default kill
        # (no cleanup) or runs stop() against a half-started owner. While `_starting` is up the handler only
        # records the request; the end of this method runs the one stop().
        self._starting = True
        previous_handlers: list = []
        try:
            if install_signal_handlers:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers.append((signum, signal.signal(signum, self._handle_signal)))
            self._start_inner(install_signal_handlers=install_signal_handlers)
        except BaseException:
            # #4282: the deferring handler stays installed THROUGH the failure cleanup (a signal now is only
            # recorded, then dropped with the failed start), so a SIGTERM cannot kill the process mid-cleanup.
            # The previous handlers go back, and `_starting` drops, only in the `finally`, after the cleanup.
            try:
                had_connections = self._owner_conn is not None or self._client_read_conn is not None
                cleanup_failed = False
                if had_connections:
                    try:
                        self._cleanup()  # closes both connections, then releases the lock itself (unless displaced)
                    except Exception as cleanup_exc:
                        # #4073: a failing cleanup must not replace the start error, and must NOT release the lock:
                        # a connection may still be open, so holding is the safe side (main()'s exit drops it).
                        # The cleanup error is logged, not chained; the ORIGINAL exception is re-raised below
                        # (a bare `raise` here would re-raise the cleanup error instead).
                        cleanup_failed = True
                        logging.getLogger("engramd_owner").warning(
                            "cleanup after a failed start itself failed (%s: %s); the maintenance lock stays held "
                            "until this process exits", type(cleanup_exc).__name__, cleanup_exc)
                if cleanup_failed:
                    raise
                if not self._displaced:
                    # A displaced owner never releases here, on any path (including the pidfile refusal, where
                    # _cleanup() has already parked the connections and nulled the attributes): its connections
                    # stay OPEN, so its lock stays held with them and the kernel drops it when main() ends the
                    # process with os._exit. Every other path releases here, idempotently.
                    self._release_maint_lock()
                raise
            finally:
                for signum, previous in previous_handlers:
                    # A failed start leaves the process as it found it; the owner is not serving. The handlers
                    # go back BEFORE `_starting` drops, so no signal in between can run stop() on the failed owner.
                    try:
                        signal.signal(signum, previous)
                    except (ValueError, TypeError, OSError):
                        pass
                self._starting = False
        # #4282: a request recorded while starting runs the one stop() with `_starting` STILL up, so a second
        # signal that lands during that stop() is only recorded again, never a second stop() (C1). The flag
        # is never cleared on this path: the owner is going down and wait_forever() returns at once.
        if self._stop_requested.is_set():
            self.stop()
            return
        # No request yet: from here a signal runs stop() directly again. Clear the flag, THEN look once more:
        # a handler runs to completion between two bytecodes of this thread, so a signal in the gap between
        # the check above and the clear was recorded (seen here), and one after the clear already ran stop()
        # with nothing recorded. Either way one signal runs stop() exactly once.
        self._starting = False
        if self._stop_requested.is_set():
            self.stop()

    def _take_maint_lock(self) -> None:
        """#3882: take the store-maintenance flock for THIS owner's own store (`self.store_path`, never
        the DB_PATH of engram_core, which this process points at its home), non-blocking. A held lock
        reads the holder file: role `owner` -> OwnerAlreadyRunning (exit 1, unchanged); anything else or
        unreadable -> OwnerStoreMaintenance (exit 6). A lock directory that cannot be used at all ->
        OwnerStoreLockDirUnusable (exit 4). Nothing is created, bound or written in any case.

        Idempotent (a held fd is kept). Two deliberate gaps, both fail-through to the checks that follow:
        a store path that does not exist yet is not locked (there is nothing to maintain, and creating
        the lock directory would break the schema gate's "a refusal creates nothing" for an absent
        store; start() takes the lock again right after the gate in case the store appeared between
        the two), and an engram_core that cannot be imported is left to the schema gate, which refuses
        it by name."""
        if self._maint_lock_fd is not None:
            return
        try:
            import engram_core
        except ImportError:
            return  # _require_store_schema_current reports it (OwnerStoreBehindSchema)
        if not os.path.lexists(self.store_path):
            return
        try:
            fd = engram_core.acquire_store_maint_lock(str(self.store_path), engram_core.STORE_MAINT_OWNER_ROLE)
        except engram_core.StoreMaintLockHeld as exc:
            if exc.holder_role == engram_core.STORE_MAINT_OWNER_ROLE:
                raise OwnerAlreadyRunning(
                    f"refusing to start: another owner holds the store (pid {exc.holder_pid or 'unknown'}, "
                    f"{exc.lock_path}); it is unaffected and nothing was created or bound"
                ) from exc
            raise OwnerStoreMaintenance(
                f"refusing to start: {exc}; nothing was created or bound. The supervisor retries with "
                f"back-off; the owner starts once that process has exited"
            ) from exc
        except engram_core.StoreMaintLockUnusable as exc:
            if exc.retryable:  # a resource limit (engram_core.STORE_MAINT_RETRYABLE_ERRNOS): a retry can clear it
                raise OwnerStoreMaintenance(
                    f"refusing to start: {exc}; nothing was created or bound. "
                    f"{engram_core.store_maint_cause_text(exc.kind)}. The supervisor retries with back-off"
                ) from exc
            # The cause sentence is engram_core's one mapping (shared with the offline tools); the remedy is
            # the owner's own: it serves the live store, so it is never told to copy it.
            remedy = {
                "planted": " Fix or remove that path, then start the owner again.",
                "permission": " Make that directory (or the directory that holds it) writable by this "
                              "account, then start the owner again.",
            }.get(exc.kind, "")
            raise OwnerStoreLockDirUnusable(
                f"refusing to start: {exc}; nothing was created or bound. "
                f"{engram_core.store_maint_cause_text(exc.kind)}.{remedy}"
            ) from exc
        self._maint_lock_fd = fd

    def _release_maint_lock(self) -> None:
        """Release the maintenance flock if this owner holds it (idempotent). Called by stop()/_cleanup()
        AFTER both store connections are closed, and by start() on a failed start."""
        fd, self._maint_lock_fd = self._maint_lock_fd, None
        if fd is None:
            return
        try:
            import engram_core

            engram_core.release_store_maint_lock(fd)
        except Exception:
            try:
                os.close(fd)  # the kernel drops the flock with the fd either way
            except OSError:
                pass

    def _setup_via_owner_flag_on(self) -> bool:
        """S-2 (#2652): whether `engramd.setup_via_owner` is the JSON boolean `true` in THIS owner's own
        config.json, read fresh through `engramd_owner_flags.flag_on` (the one definition of "on"). Every other
        outcome (no key, another value, an unreadable config, any error from the read) is OFF: the flag fails
        closed, so an unreadable config is never a way to turn it on. Reads one file; creates nothing."""
        import engramd_owner_flags as eof

        try:
            return eof.flag_on(SETUP_VIA_OWNER_FLAG_KEY, self.engram_home / "config.json") is True
        except Exception:
            return False

    def _setup_run_on_owner_conn(self) -> dict:
        """S-2 (#2652): the ONE place the store's one-time setup (the migration ladder and its self-heals, the ONE
        `engram_core._run_db_one_time_setup`) runs on `_owner_conn`, under the same two locks `_get_db` takes in the
        same order: the in-process `_db_setup_lock`, then the cross-process setup lock (server-class wait). Shared by
        start() (`_run_one_time_setup_on_owner_conn`, which raises) and the `ensure_setup` op (which answers).
        The maintenance lock was taken first, in start(), and setup never takes it (a lock-order cell pins both).
        `_owner_conn` needs `sqlite3.Row` rows for the ladder (as `_get_db`'s connection has), so it is set for the
        call and put back.

        Returns the record of the run: `outcome` (backup, failed_rung, error, null_embeddings[_error]), `required`
        (this build's LATEST_SCHEMA_VERSION), `before` (`user_version` at entry, None if it could not be read),
        `found` (`user_version` afterwards; None when the lock was not obtained or the setup raised), `lock_error` (a
        DbSetupLockError, or None) and `raised` (the exception the setup raised, or None). It does not judge the
        run; the callers do."""
        core = _engram_core(self.engram_home)
        conn = self._owner_conn
        outcome: dict = {}
        self._setup_outcome = outcome  # the record of this setup (backup, failed_rung, error, null_embeddings)
        run: dict = {"outcome": outcome, "required": core.LATEST_SCHEMA_VERSION, "before": None, "found": None,
                     "lock_error": None, "raised": None}
        try:
            with core._db_setup_lock:
                setup_fd = core._acquire_db_setup_lock(core.SETUP_WAIT_OWNER)
                try:
                    previous_factory = conn.row_factory
                    conn.row_factory = sqlite3.Row
                    try:
                        run["before"] = conn.execute("PRAGMA user_version").fetchone()[0]
                        core._run_db_one_time_setup(conn, outcome, via_owner_conn=True)
                    finally:
                        conn.row_factory = previous_factory
                finally:
                    core._release_db_setup_lock(setup_fd)
        except core.DbSetupLockError as exc:
            run["lock_error"] = exc
            return run
        except Exception as exc:
            run["raised"] = exc
            return run
        run["found"] = conn.execute("PRAGMA user_version").fetchone()[0]
        return run

    def _setup_left_behind_cause(self, run: dict, core) -> str:
        """The cause text for a setup that returned but left the store below LATEST_SCHEMA_VERSION: the backup
        failure (no rung ran), the rung that raised (the rungs before it landed), or neither."""
        outcome = run["outcome"]
        backup = outcome.get("backup", "ok")
        rung = outcome.get("failed_rung")
        if backup != "ok":
            return f"pre-migration backup failed: {_capped_reason(backup, self.engram_home)} (no rung ran)"
        if rung is not None:
            what = core._RUNG_WHAT.get(rung, "no description")
            return (f"migration rung {rung} ({what}) raised: "
                    f"{_capped_reason(outcome.get('error', ''), self.engram_home)}")
        return "no rung reported an error"

    def _run_one_time_setup_on_owner_conn(self) -> None:
        """S-2 (#2652): start()'s setup on the owner connection (`_setup_run_on_owner_conn`), then the real schema
        gate: `PRAGMA user_version` must be at least `LATEST_SCHEMA_VERSION`, else OwnerSetupFailed naming the
        cause the setup recorded (exit 7; nothing is bound)."""
        core = _engram_core(self.engram_home)
        run = self._setup_run_on_owner_conn()
        if run["lock_error"] is not None:
            raise OwnerSetupFailed(
                f"setup lock not obtained ({type(run['lock_error']).__name__}), so the one-time setup did not run. "
                f"{_SETUP_FAILED_TAIL}"
            ) from run["lock_error"]
        if run["raised"] is not None:
            exc = run["raised"]
            raise OwnerSetupFailed(
                f"the one-time setup raised {type(exc).__name__}: "
                f"{_capped_reason(str(exc), self.engram_home)}. {_SETUP_FAILED_TAIL}"
            ) from exc
        required, found = run["required"], run["found"]
        if found >= required:
            return
        cause = self._setup_left_behind_cause(run, core)
        raise OwnerSetupFailed(
            f"setup left the store at schema version {found}, this owner needs {required}: {cause}. "
            f"{_SETUP_FAILED_TAIL}"
        )

    def _handle_ensure_setup(self, params: dict, deadline: float) -> dict:
        """The typed `ensure_setup` op (kind `write`; S-2, #2652): re-run the store's one-time setup on the owner's own
        connection, the SAME function start() runs (`_setup_run_on_owner_conn`), and say what it found. Wire: params
        = {} (any key is refused by name). It is the owner's answer to a server (flag `setup_via_owner`) that must not
        set up the store itself beside a live owner. The same-uid peer check is the one every op gets.

        Like the other writes it takes `_owner_lock` (waiting at most OWNER_WRITE_LOCK_WAIT, `busy` otherwise) and
        re-checks the displacement and the open-transaction guard under it. It does NOT go through `_owner_write`'s
        restrictive authorizer: the setup is DDL by design, and runs under the owner's internal authorizer as at start.

        Answer (never a bare ok): `state` -- "current" (`user_version` at entry was already at this build's
        LATEST_SCHEMA_VERSION and the setup raised nothing), "migrated" (it was below and is now at or above), "failed"
        (the setup raised, or the store is still below); `user_version` (after); `owner_latest_schema_version` (this
        owner's own LATEST); `null_embeddings` (int) or, when that count failed, `null_embeddings_error` (a class
        name); for "failed" also `error` (capped by the one capping function: no path, printable, at most
        SETUP_FAILED_MESSAGE_CHARS in total), `backup` and `failed_rung`.

        Returns that answer dict itself (flat), or a typed rejection dict (it carries `status`); the method table's
        entry puts the answer in the `ok` envelope (`_ensure_setup_wire`)."""
        if not isinstance(params, dict) or params:
            keys = sorted(map(str, params)) if isinstance(params, dict) else ["<params>"]
            return _df_rejection(
                "invalid_params",
                "ensure_setup takes no parameters; got: " + ", ".join(keys),
                "send an empty params object",
            )
        budget = max(0.0, min(OWNER_WRITE_LOCK_WAIT, deadline - time.monotonic()))
        if not self._owner_lock.acquire(timeout=budget):
            return _use_reward_busy("the owner's write lock was not free within the lock-wait budget", None)
        try:
            conn = self._owner_conn
            if conn is None or self._displaced:
                return _df_rejection("ensure_setup_owner_stopping", "the owner is stopping or its store handle is gone",
                                     "retry once the owner is running again")
            try:
                engram_walguard.assert_not_displaced(str(self.store_path))
            except engram_walguard.SubstrateDisplaced as exc:
                self._displaced = True
                return _displaced_rejection(exc)
            if conn.in_transaction:
                return _df_rejection(
                    "ensure_setup_txn_open", "the owner's store connection already has a transaction open",
                    "owner defect: a previous user of the connection left a transaction open; see the owner log")
            try:
                core = _engram_core(self.engram_home)
                run = self._setup_run_on_owner_conn()
                if (run["raised"] is not None or run["lock_error"] is not None) and conn.in_transaction:
                    # A setup that raised after a write leaves its implicit transaction open. At start() the process
                    # exits; beside a live owner every later write (this op included) would answer `*_txn_open` until
                    # a restart. `_owner_write` rolls back on any exit; so does this (reviewer-fairy finding, 12-12).
                    conn.rollback()
                if run["found"] is None:  # the lock was not obtained, or the setup raised: say where the store stands
                    try:
                        run["found"] = conn.execute("PRAGMA user_version").fetchone()[0]
                    except Exception:
                        run["found"] = None
            except Exception as exc:
                logging.getLogger("engramd_owner").error("ensure_setup: the setup run could not complete", exc_info=True)
                return _df_rejection(
                    "ensure_setup_unavailable", f"the one-time setup could not run ({type(exc).__name__})",
                    "see the owner log")
        finally:
            self._owner_lock.release()
        outcome, required, before, found = run["outcome"], run["required"], run["before"], run["found"]
        raised = run["lock_error"] is not None or run["raised"] is not None
        failed = raised or found is None or found < required
        answer: dict = {"owner_latest_schema_version": required, "user_version": -1 if found is None else found}
        if not failed:
            answer["state"] = "migrated" if (before is not None and before < required) else "current"
        else:
            if run["lock_error"] is not None:
                error = f"setup lock not obtained ({type(run['lock_error']).__name__}), so the one-time setup did not run"
            elif run["raised"] is not None:
                error = f"the one-time setup raised {type(run['raised']).__name__}: {run['raised']}"
            elif found is None:
                error = "the store's schema version could not be read after the setup"
            else:
                error = self._setup_left_behind_cause(run, core)
            answer["state"] = "failed"
            answer["error"] = core.capped_for_agent(error, self.engram_home, SETUP_FAILED_MESSAGE_CHARS)
            answer["backup"] = _capped_reason(outcome.get("backup", "ok"), self.engram_home)
            answer["failed_rung"] = outcome.get("failed_rung")
        if "null_embeddings" in outcome:
            answer["null_embeddings"] = outcome["null_embeddings"]
        elif "null_embeddings_error" in outcome:
            answer["null_embeddings_error"] = outcome["null_embeddings_error"]
        return answer

    def _start_inner(self, *, install_signal_handlers: bool = True) -> None:
        """The body of start(): bind the socket, open the store, and begin serving in a
        background thread. Returns once the accept loop is running.

        Raises OwnerAlreadyRunning if a confirmably-live owner already
        holds this seat's socket (contract item 1, and #3152 item 3's
        bind()-race variant) -- nothing is touched in that case; the
        existing owner is left completely unaffected. Raises
        OwnerPermissionUnsupported if this seat's platform/tooling cannot
        support the socket permission layer (#3194). Raises
        OwnerStalePathUnsafe if something other than a plain, ownerless
        socket sits at the socket path (#3194, design doc §2.4).
        Raises OwnerPythonTooOld if the running Python's sqlite3 lacks
        `Connection.setlimit` (Python < 3.11) -- before anything is created
        (#3349). Raises OwnerSocketPathTooLong if the socket path exceeds
        the AF_UNIX byte limit -- before engram_home or run/ is created
        (#3696; per-platform limit since #3666). Raises OwnerAclNotStripped
        if the run/ ACL read back through the strip's fd still carries any
        entry beyond the base triple, or cannot be read back (#3698; on
        Darwin also if run/ is not mode 0700 after the strip, #3666) --
        before the stale-socket check and the bind. On Darwin, raises
        OwnerHomeTccProtected if engram_home is under ~/Documents,
        ~/Desktop or ~/Downloads -- before anything under it is read or
        created (#3666).
        Raises OwnerPidfileNotRegular if the pidfile path exists and is
        not a regular file (#3768) -- before the stale-socket check and the
        bind in the common case; a path that turns non-regular between that
        check and the pidfile write is refused there, after cleaning up.
        Raises OwnerStoreBehindSchema if knowledge.db does
        not exist, cannot be read, or has `PRAGMA user_version` below
        `engram_core.LATEST_SCHEMA_VERSION` (#3753) -- before anything is
        created or opened read-write, so the refusal creates no knowledge.db
        and no run/. Raises OwnerStorePathNotRegular if the store path is not
        a regular file (FIFO, directory, socket), checked before any open, since
        a read-only open of a FIFO would block (a WAL-mode store may gain -wal/-shm sidecars (no row data) from
        the read-only probe).

        `install_signal_handlers=False` (tests only -- see
        tests/test_engramd_owner.py's owner_running fixture) skips
        registering SIGTERM/SIGINT handlers, since signal.signal() is
        process-global and installing handlers repeatedly across a test
        session would clobber pytest's own signal handling. The cleanup
        path this skips is otherwise identical: the real handler
        (_handle_signal) just calls .stop(), the same method tests call
        directly.
        """
        # The refusals that precede any filesystem mutation (platform support,
        # socket-path length, Darwin TCC home, a non-regular pidfile), in one
        # place so `--preflight` runs exactly these and cannot drift from them
        # (#3709).
        self.check_start_refusals()

        # #3349: refuse on a Python without sqlite3 setlimit (< 3.11)
        # before ANY file, connection, socket or thread exists.
        _require_sqlite_setlimit()

        # R4 (#3196): the dynamic-template escape hatch is resolved FIRST,
        # before any file, connection or socket is touched -- a flag set on
        # a non-dev install raises DynamicTemplatesRefused with nothing
        # to clean up.
        dynamic_templates = rr.resolve_dynamic_flag(
            os.environ, _read_install_tier(self.engram_home)
        )

        # #3882: the store-maintenance lock comes FIRST among everything that touches the store, before
        # the schema probe below, so an owner never probes a store an offline repair is in the middle
        # of changing. Held for this owner's whole lifetime (released in _cleanup(), after both
        # connections close; the kernel releases it if this process dies).
        self._take_maint_lock()

        # S-2 (#2652): read ONCE per start, fresh from this owner's own config.json (JSON `true` only).
        # ON changes three things below and nothing else: the schema gate before the first mkdir becomes a
        # PRE-gate that leaves the version comparison out, the owner runs the store's one-time setup on its
        # own connection, and the real comparison then runs after setup, before the client-read connection
        # opens and before the bind. OFF is the order this method always had.
        setup_via_owner = self._setup_via_owner_flag_on()

        # #3753: refuse a store that is behind this code's schema (or absent) BEFORE the
        # first filesystem mutation (the mkdir below) and so before any connect() to it:
        # a read-only probe, so a refusal creates no knowledge.db and no run/ (a WAL-mode
        # store may gain -wal/-shm sidecars (no row data): SQLite makes them even for mode=ro).
        # It sits after every pure refusal above (platform, path length, TCC, setlimit,
        # dynamic flag), which touch nothing, and ahead of the live-owner check below:
        # a second launch against a behind store is told about the store, not the seat.
        if setup_via_owner:
            _require_engram_store_for_setup(self.store_path)
        else:
            _require_store_schema_current(self.store_path)
        # The store passed the gate, so it exists: if it did not when the lock was first tried (it was
        # created in between), take the lock now, before anything below opens it.
        self._take_maint_lock()

        self.engram_home.mkdir(parents=True, exist_ok=True)

        # `run/` (the socket's parent) MUST be hardened -- and, load-
        # bearing, its own symlink/ownership refusal checked -- BEFORE
        # `_check_stale_socket_or_raise()` runs, not merely before
        # `_harden_run_dir()`'s own chmod/ACL-strip calls (#3194, Mira's
        # ordering finding on #3201's exact head 18cd14b2: with the
        # OLD ordering, `self.socket_path` -- which traverses `run/` as a
        # path COMPONENT -- resolves through a `run -> elsewhere` symlink
        # before `_harden_run_dir()` ever got a chance to refuse it, so
        # `_check_stale_socket_or_raise()`'s own `os.lstat(self.socket_path)`
        # (which only refuses the FINAL path component's symlink-ness, not
        # symlinks earlier in the path) could still find-and-unlink a
        # stale socket sitting under the symlink's target -- a path-
        # following side effect that landed before any guard ran, exact-
        # head reproduced with `home/run -> outside` + a stale
        # `outside/engramd.sock`). Hardening `run/` first means every
        # later use of `self.socket_path` in this method is already known
        # to traverse a plain, owned directory, never a redirect. Run on
        # EVERY start(), not just first-creation -- defense in depth so a
        # pre-existing `run/` from an old install gets re-secured too
        # (design doc §2.1's "created 0700 at bind time" language, read
        # literally).
        self._harden_run_dir()

        self._check_stale_socket_or_raise()

        # One process, TWO open connections on the store (design doc SS3;
        # docs/internal/2652-security-slice-design.md SS3.1) -- opened once here
        # and held for this owner's lifetime; snapshot() backs up FROM
        # the owner-internal connection object (contract item 5). No
        # domain-engine/manager machinery sits on top of either in this
        # build. sqlite3.connect() creates an empty file if store_path
        # doesn't yet exist -- acceptable here: nothing in this build's
        # contract requires the store to pre-exist, and a real seat's
        # bootstrap already creates knowledge.db before any daemon
        # starts.
        # Fresh connections, fresh verdict: a previous run's displacement
        # says nothing about the connections opened here.
        self._displaced = False
        self._owner_conn = sqlite3.connect(str(self.store_path), check_same_thread=False)
        self._fill_vec_state = None  # a fresh connection: the vec0 probe (#3879) starts over
        self._shadow_tables_marked = False
        # Permissive by DESIGN, not authorizer-less -- see the module
        # docstring's "Two connections" section and
        # _owner_internal_authorizer's own docstring for why.
        self._owner_conn.set_authorizer(_owner_internal_authorizer)

        if setup_via_owner:
            # S-2 (#2652): the one-time setup, on the connection just opened, BEFORE the client-read
            # connection and its read-template registry (both classify against the schema they find, so
            # they must find the migrated one) and before the bind. Raises OwnerSetupFailed (exit 7) when
            # the store is still behind afterwards; start()'s failure path then closes this connection and
            # releases the maintenance lock, and no socket has been bound.
            self._run_one_time_setup_on_owner_conn()

        # The permanently-restrictive client-read connection -- opened
        # against the SAME store_path, its authorizer set ONCE here and
        # never swapped/toggled/reset for any operation. Its
        # SQLITE_LIMIT_LENGTH bound (the size axis of SS4's three
        # resource bounds) is likewise set once, at open time.
        self._client_read_conn = sqlite3.connect(str(self.store_path), check_same_thread=False)
        self._client_read_conn.set_authorizer(_client_read_authorizer)
        self._client_read_conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, CLIENT_READ_LIMIT_LENGTH)

        # The structurally-isolated object a future client-facing read
        # would call through (test 22) -- holds ONLY the connection just
        # opened above, never `_owner_conn`.
        # U4c (#3196): the read-template registry, loaded and RE-CLASSIFIED
        # against the live store's schema (R12) BEFORE the socket binds.
        # Any load problem yields an EMPTY registry (everything refused),
        # never a permissive one.
        self._client_read_gate = _ClientReadGate(
            self._client_read_conn, self._load_read_registry(dynamic_templates), home=self.engram_home
        )

        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._bind_socket_or_raise()
        # Ownership flag flips ONLY after bind() succeeds -- mirrors
        # engram-surface-daemon.py's _bound_socket exactly: cleanup()'s
        # socket unlink is gated on this, never on pidfile identity alone,
        # so a process that never actually bound never deletes a live
        # holder's socket.
        self._bound_socket = True
        # The socket's own mode, set explicitly rather than left to
        # whatever the process umask produces (#3194, design doc §2.1/P5:
        # a plain bind() leaves the socket at 0755). Defense-in-depth --
        # the `run/` directory above is the primary gate.
        os.chmod(str(self.socket_path), SOCKET_FILE_MODE)
        self._server.listen(self.listen_backlog)  # OWNER_LISTEN_BACKLOG (#3680)
        self._server.settimeout(self.accept_poll_interval)

        self._write_pidfile()

        # #4282: the signal handlers are installed in start(), before anything above is created.
        self._shutdown.clear()
        self._lockwait.set_family_map(_load_lockwait_family_map())  # #4234: before the first read can arrive
        self._lockwait.start(LOCKWAIT_FLUSH_INTERVAL_S)
        self._report_unblock_state_at_start()  # #4421: loud, never fatal
        with self._owner_lock:
            self._ledger_prune_locked()  # #5298: loud, never fatal
        try:
            self._wake_r, self._wake_w = socket.socketpair()
            self._wake_r.setblocking(False)
            self._wake_w.setblocking(False)
            # Made and registered here, so that a full descriptor table fails the start (#5579).
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._server, selectors.EVENT_READ)
            self._selector.register(self._wake_r, selectors.EVENT_READ)
            self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._accept_thread.start()
        except BaseException:
            self._accept_thread = None  # never started: nothing to join
            if self._selector is not None:
                self._selector.close()
            self._close_wake_pair()
            raise
        self._publish_start_if_configured()  # #5100 slice 3: last, so a failure here never undoes a start

    def _report_unblock_state_at_start(self) -> None:
        """#4421: an unreadable or malformed unblock-run file is reported at owner start (log + stderr) and refused by name
        on every run call; it is never treated as 'no run' and never overwritten."""
        try:
            UnblockRunStore(self.engram_home / UNBLOCK_RUNS_FILENAME).load()
        except UnblockStateError as exc:
            msg = (f"unblock runs: the state file is unusable and every unblock-run call will be refused until it is "
                   f"repaired or removed: {exc}")
            # #5058: the logger line is the one write (the root handler `main()` installs puts it on stderr,
            # with the UTC prefix); a second print() of the same text would now write it twice.
            logging.getLogger("engramd_owner").error(msg)

    # -- snapshot publish (#5100 slice 3) -----------------------------------------------------

    def _publish_log(self, key: tuple, level: int, msg: str, *args) -> None:
        """One publish log line through the publish limiter (same lazy window as the other owner logs, with the
        suppressed-count tail). Never raises."""
        try:
            carried = self._publish_log_limiter.admit(
                key, time.monotonic(), PUBLISH_LOG_WINDOW_S, PUBLISH_LOG_MAX_KEYS)
            if carried is None:
                return
            tail = f"; {carried} suppressed in the previous window" if carried else ""
            logging.getLogger("engramd_owner").log(level, msg + "%s", *args, tail)
        except Exception:
            pass

    def _publish_configure(self) -> bool:
        """Read `<home>/config.json` and decide what this seat publishes, by the switch table in
        `engram_snapshot_views` (#5100 slice 5): no block means the own view on and the shared view off;
        `enabled: false` means everything off; `enabled: true` means the own view on unless `own_view: false`
        and the shared view (`narrow` or `full`) as configured; a block that is present but invalid means
        everything off, with slice 1's reason logged by name. True when any view is on (the plan is stored in
        `_publish_plan`, the config the thread ticks on in `_publish_cfg`). The owner keeps running either
        way."""
        try:
            import engram_snapshot_narrow  # noqa: F401  (a seat whose package lacks it publishes nothing)
            import engram_snapshot_views as views
        except Exception as exc:
            self._publish_log(("import",), logging.WARNING,
                              "snapshot publish unavailable: %s: %s", type(exc).__name__, exc)
            return False
        plan = views.plan_from_home(self.engram_home)
        if plan.own_state == "off_config_invalid":
            self._publish_log(("config", plan.off_reason.split(":", 1)[0]), logging.WARNING,
                              "snapshot publish disabled by its config block (%s); the own view is off too",
                              plan.off_reason)
        elif plan.off_reason:
            self._publish_log(("own_off", plan.own_state), logging.WARNING,
                              "snapshot publish: the own view is off (%s)", plan.off_reason)
        elif plan.own_state in ("off_enabled_false", "off_own_view_false"):
            self._publish_log(("own_off", plan.own_state), logging.INFO,
                              "snapshot publish: the own view is off by this seat's own setting (%s)",
                              plan.own_state)
        if not (plan.own or plan.shared is not None):
            return False
        self._publish_plan = plan
        self._publish_cfg = plan.tick_cfg
        return True

    def _publish_start_if_configured(self) -> None:
        """Start the publish thread (a daemon) when `_publish_configure()` says so. Never raises: a seat that cannot
        publish still serves."""
        try:
            if not self._publish_configure():
                return
            th = threading.Thread(target=self._publish_loop, name="engramd-publish", daemon=True)
            self._publish_thread = th
            th.start()
        except Exception:
            self._publish_thread = None
            logging.getLogger("engramd_owner").error("snapshot publish thread did not start", exc_info=True)

    def _publish_loop(self) -> None:
        """The thread body: tick, then wait on the stop Event (never `time.sleep`, so stop() is not held up by a
        tick's wait). Never raises out of the thread."""
        while not self._publish_stop.is_set():
            try:
                self._publish_tick()
            except Exception:
                self._publish_log(("tick_error",), logging.ERROR, "snapshot publish tick failed", )
                logging.getLogger("engramd_owner").debug("snapshot publish tick traceback", exc_info=True)
            if self._publish_stop.wait(self._publish_wait_s):
                break

    def _publish_poll_log(self) -> None:
        """Re-parse `session_log.md` only when its (size, mtime_ns) changed, through the ONE parser the server also
        uses. A missing, unreadable or header-less log leaves the last seen header as it was."""
        try:
            st = os.stat(self._publish_log_path)
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            sig = None
        if sig == self._pub_log_sig:
            return
        self._pub_log_sig = sig
        if sig is None:
            return
        ts = _last_checkpoint_timestamp(self._publish_log_path)
        if ts is not None:
            self._pub_ckpt_seen = ts

    def _publish_tick(self) -> str:
        """One wake of the publish thread: decide whether a publish is due and, if so, run it. Returns the outcome
        word (`idle`, `deferred`, `published`, or the reason a due publish did not happen).

        Due when ANY of: the first tick after start (the start publish); `interval_minutes` since the end of the
        last SUCCESSFUL publish; a checkpoint header (nap or sleep) different from the one last published for; the
        retry of a failed attempt. Only the FIRST attempt of a start or interval publish is never delayed. A
        trigger-driven publish (a new header) and every retry after a failed attempt (start, interval or trigger)
        wait until PUBLISH_MIN_GAP_S after the END of the last build: they are DEFERRED to the gap's end, never
        dropped, and several triggers inside one gap give one publish at its end. So a build that keeps failing is
        tried once per gap, not once per tick. The gap is a fixed constant, with no config field. A retry builds only
        the views that failed (own, and the shared narrow or full one, are separate views): a view that succeeded is
        next built at its own start, interval or header, not at its neighbour's retry.

        Every attempt that calls `_publish_build` logs `snapshot publish: outcome <reason>, duration_ms <n>,
        lock_held_ms <n>`, so the 95th-percentile build duration and the time `_owner_lock` was held can be read
        from the log after the first day of real publishes. The gap is only a real bound on the lock's hold while
        `lock_held_ms` stays well under it: read its percentile, expect it under about a tenth of the gap (30 s),
        and raise the gap, not rush the build, if it is not."""
        if self._publish_stop.is_set():
            return "stopping"
        cfg = self._publish_cfg
        if cfg is None:
            return "unconfigured"
        now = self._publish_clock()
        self._publish_wait_s = PUBLISH_TICK_S
        self._publish_poll_log()
        seen = self._pub_ckpt_seen
        start_due = self._pub_last_attempt is None
        interval_due = self._pub_last_ok is not None and now - self._pub_last_ok >= cfg.interval_minutes * 60
        trigger_due = seen is not None and seen != self._pub_ckpt_published
        retry_due = bool(self._pub_failed_views)
        if not (start_due or interval_due or trigger_due or retry_due):
            return "idle"
        # Only the FIRST attempt of a start or interval publish skips the gap; any retry after a failed attempt
        # (start, interval or trigger) is gated like a trigger.
        if not (start_due or (interval_due and not retry_due)):
            left = self._pub_last_attempt + PUBLISH_MIN_GAP_S - now
            if left > 0:
                self._publish_wait_s = min(PUBLISH_TICK_S, max(left, 0.1))
                return "deferred"
        # A start, an interval or a header builds every planned view. A pure retry (none of those due) builds only the
        # views that failed, so a view that is fine is not rebuilt and fsynced at every retry of its neighbour.
        planned = self._planned_publish_views()
        retry_only = self._pub_failed_views & planned
        only = None if (start_due or interval_due or trigger_due or not retry_only or retry_only >= planned) \
            else retry_only
        started = time.monotonic()
        self._pub_lock_held_ms = 0
        outcome, ran, ok = self._publish_build(cfg, only)
        took_ms = int((time.monotonic() - started) * 1000)
        self._publish_log(("attempt", outcome), logging.INFO if ok else logging.WARNING,
                          "snapshot publish: outcome %s, duration_ms %d, lock_held_ms %d",
                          outcome, took_ms, self._pub_lock_held_ms)
        if ran:
            ended = self._publish_clock()  # the gap and the interval run from the END of the build
            self._pub_last_attempt = ended
            failed = set(self._pub_build_failed)
            self._pub_failed_views = failed
            # The interval and the header are satisfied by a build of EVERY planned view that left at least one view
            # published; a failed view is then retried on its own. A retry of a subset never moves them.
            if only is None and (ok or failed != planned):
                self._pub_last_ok = ended
                self._pub_ckpt_published = seen
        return outcome

    def _planned_publish_views(self) -> "set[str]":
        """The names of the views the plan publishes: the shared view's own name ("narrow" or "full") and "own"."""
        plan = self._publish_plan
        names: "set[str]" = set()
        if plan is not None:
            if plan.shared is not None:
                names.add(plan.shared.view)
            if plan.own and plan.own_cfg is not None:
                names.add("own")
        return names

    def _publish_build(self, cfg, only=None) -> "tuple[str, bool, bool]":
        """Build and publish, one build at a time: (outcome, ran, ok). `only`, when given, is the set of view names
        to build (a retry of the views that failed); the names of the views that failed are left in
        `_pub_build_failed`. A build that finds another one running returns `busy` at once: `_publish_build_mutex`
        is taken without waiting, before anything else, and never while `_owner_lock` is held.

        Three stages (engram#5514), and `_owner_lock` is held for the middle one alone. A stopping owner, a displaced
        one or one without a connection does none of them. PREPARE, without the lock: destination checks, the own
        directory's ignore file, the stats read. READ, under the lock: the stop flag, the connection (read from
        `self`, never captured earlier), displacement and an open transaction are checked before anything touches the
        connection; then the one store read for both views; the finally, still under the lock, rolls back a leaked
        transaction and puts `_owner_internal_authorizer` back in its OWN try (a failure to restore is logged and
        never falls back to `set_authorizer(None)`: the build authorizer that stays is fail-closed). WRITE, without
        the lock and without the connection: the view files. It mirrors `_owner_write` in the lock's budget: the
        publish never waits for it unboundedly, and a wait ends as soon as the stop flag is set.

        Before EACH view's file step the stop flag (outcome `stopping`) and then displacement (outcome `displaced`)
        are looked at again: either one leaves that view and all later ones unwritten and failed, and the build
        counts as not run. A view already published stays published. A window stays between that check and the
        rename inside the file step; it is accepted.

        `_publish_build_deadline_s` runs from the start of the build, the lock wait included, and covers the stats
        read and the store read. The file steps have no cut-off, so it is not a limit on the whole build."""
        deadline = time.monotonic() + self._publish_build_deadline_s
        mutex = self._publish_build_mutex
        if not mutex.acquire(blocking=False):
            return "busy", False, False
        try:
            return self._publish_build_alone(only, deadline)
        finally:
            mutex.release()

    def _publish_build_alone(self, only, deadline: float) -> "tuple[str, bool, bool]":
        """The body of `_publish_build`, run with `_publish_build_mutex` held."""
        self._pub_build_failed = set()  # reset once the mutex is held; the tick reads it only if `ran`
        if self._publish_stop.is_set():
            return "stopping", False, False
        # the cheap early exit, as for the stop flag: a build that cannot read prepares nothing (a displaced owner's
        # builds never count as run, so it would do so at every tick). The check that counts is the one under the lock.
        if self._displaced or self._owner_conn is None:
            return "no_conn", False, False
        import dataclasses
        import engram_snapshot_views as views

        def build_error(exc):
            self._publish_log(("build_error", type(exc).__name__), logging.ERROR,
                              "snapshot publish raised %s: %s", type(exc).__name__, exc)
            return "build_error", True, False

        attempted: "set[str]" = set()
        try:
            plan = self._publish_plan
            attempted = self._planned_publish_views()
            if only is not None:
                attempted = attempted & set(only)
                if plan.shared is not None and plan.shared.view not in attempted:
                    plan = dataclasses.replace(plan, shared=None)
                if "own" not in attempted:
                    plan = dataclasses.replace(plan, own=False)
            prep = views.prepare_publish(plan, deadline=deadline)
        except Exception as exc:
            self._pub_build_failed = set(attempted)
            return build_error(exc)

        waited_until = time.monotonic() + self._publish_lock_budget_s
        # the lock object is captured ONCE: what is acquired is what is released, even if a caller swaps the
        # attribute meanwhile (#5100 slice 5: the publish thread now runs on every seat by default, so a test that
        # swaps `_owner_lock` while it builds must not leave the original lock held forever)
        lock = self._owner_lock
        while True:
            if self._publish_stop.is_set():  # the cheap early exit; the check that counts is the one under the lock
                return "stopping", False, False
            left = waited_until - time.monotonic()
            if left <= 0:
                return "busy", False, False
            if lock.acquire(timeout=min(0.25, left)):
                break
        acquired = time.monotonic()
        read_error = None
        try:
            if self._publish_stop.is_set():
                return "stopping", False, False
            conn = self._owner_conn
            if conn is None or self._displaced:
                return "no_conn", False, False
            try:
                engram_walguard.assert_not_displaced(str(self.store_path))
            except engram_walguard.SubstrateDisplaced as exc:
                return self._publish_displaced(exc), False, False
            if conn.in_transaction:
                self._publish_log(("txn_open",), logging.ERROR,
                                  "snapshot publish skipped: the owner connection has a transaction open "
                                  "(owner defect: a previous user left it open)")
                return "txn_open", False, False
            self._pub_build_failed = set(attempted)  # until the build says otherwise (a raise fails them all)
            try:
                # both views (the shared one and the seat's own) are read from ONE read snapshot of `conn`
                views.read_publish(prep, conn, _owner_internal_authorizer)
            except Exception as exc:
                read_error = exc
            finally:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    self._publish_log(("rollback",), logging.ERROR,
                                      "snapshot publish final rollback failed", )
                try:
                    conn.set_authorizer(_owner_internal_authorizer)
                except Exception:
                    self._publish_log(("restore",), logging.ERROR,
                                      "snapshot publish authorizer restore failed; the build authorizer stays")
        finally:
            self._pub_lock_held_ms = int((time.monotonic() - acquired) * 1000)
            lock.release()
        # From here on NOTHING touches the owner connection: another thread may be writing on it, or it may be closed.
        if read_error is not None:
            return build_error(read_error)

        abandoned = []  # the outcome word, once a check before a file step has refused

        def before_view(view):
            if self._publish_stop.is_set():
                abandoned.append("stopping")
                return "stopping", "the owner is stopping"
            try:
                engram_walguard.assert_not_displaced(str(self.store_path))
            except engram_walguard.SubstrateDisplaced as exc:
                abandoned.append(self._publish_displaced(exc))
                return "displaced", str(exc)
            return None

        try:
            # each view has its own staged write, and a failure in one is that view's result, not the other's
            results = views.write_publish(prep, before_view=before_view)
            bad = [r for r in results if not r.ok]
            for r in bad:
                # named, and logged at EVERY publish it stops (not rate-limited away): a stopped publish
                # must never read as a quiet seat
                logging.getLogger("engramd_owner").warning(
                    "snapshot publish refused (%s) in the %s view: %s", r.reason, r.view, r.detail)
            # the stats read (#5100 slice 5b) never stops a graph view; its failure is logged BY NAME (the
            # exception class, never its text) at every publish it affects, not rate-limited away
            for name in sorted({r.stats_error for r in results if r.stats_error}):
                logging.getLogger("engramd_owner").warning(
                    "snapshot publish: stats_error %s: the event-log index could not be read, so the views "
                    "published without stats (stats_state error)", name)
            for r in results:
                if r.ok and r.first:
                    line = views.first_publish_message(r.view, r.path, self.engram_home)
                    if line:
                        logging.getLogger("engramd_owner").info("%s", line)
            self._pub_build_failed = {r.view for r in bad}
        except Exception as exc:
            return build_error(exc)
        if abandoned:
            return abandoned[0], False, False
        return (bad[0].reason if bad else "published"), True, not bad

    def _publish_displaced(self, exc) -> str:
        """A publish found the substrate displaced: remember it, log it, and name the outcome."""
        self._displaced = True
        self._publish_log(("displaced",), logging.WARNING,
                          "snapshot publish stopped: substrate displaced: %s", exc)
        return "displaced"

    def _stop_publish_thread(self) -> bool:
        """Set the stop flag and join the publish thread, waiting at most `_publish_join_timeout_s`. True when it
        has ended (or never ran). False (and `_publish_stuck`) when it is still alive: the caller then closes the
        connections only if it gets `_owner_lock` (no build is reading), and parks them otherwise.

        Why the join cannot deadlock, on the signal path included: it runs BEFORE `_cleanup` takes `_owner_lock`,
        so the stopping thread never waits for that lock while a joined thread waits for it back. The publish
        thread's own lock waits are bounded and sliced (they end within a slice of the flag being set) and its reads
        are cut off by the build's deadline; a file step has no cut-off. So the join itself has a timeout. If the
        join times out, `_cleanup` waits at most `_publish_stuck_lock_wait_s` more for the lock, so the whole stop
        is bounded by the join timeout plus that lock wait."""
        th = self._publish_thread
        self._publish_stop.set()
        if th is None or th is threading.current_thread():
            return True
        th.join(timeout=self._publish_join_timeout_s)
        if th.is_alive():
            self._publish_stuck = True
            logging.getLogger("engramd_owner").error(
                "snapshot publish thread still running after %.1f s; the store connections are closed only if the "
                "owner lock is free, else parked",
                self._publish_join_timeout_s)
            return False
        return True

    @staticmethod
    def _kind_of_mode(mode: int) -> str:
        return describe_file_kind(mode)

    def _pidfile_refusal_text(self, mode: int | None, nlink: int | None = None) -> str:
        if mode is not None and stat.S_ISREG(mode) and nlink is not None and nlink != 1:
            what = f"has {nlink} hard links, not a single regular file"
        else:
            kind = self._kind_of_mode(mode) if mode is not None else "non-regular file"
            what = f"is a {kind}, not a regular file"
        return (
            f"refusing to start: the pidfile path {self.pid_path} {what}; "
            f"nothing was bound. Remove it and start again"
        )

    def _pidfile_not_writable_text(self) -> str:
        """The refusal text for EACCES/EPERM on the pidfile write. True in both
        cases the errno covers (#4068), decided by one `lstat` of the path at
        the point of the error: the pidfile exists (the file's mode is the
        problem), or it does not and its DIRECTORY is not writable."""
        try:
            os.lstat(self.pid_path)
        except OSError as lstat_exc:
            directory = os.path.dirname(str(self.pid_path)) or "."
            # ENOENT: the pidfile is plainly absent. Any other lstat failure (e.g. a
            # directory that cannot be searched) means we could not check, so say so.
            absent = (
                "does not exist"
                if isinstance(lstat_exc, FileNotFoundError)
                else "does not exist or cannot be checked"
            )
            return (
                f"refusing to start: the pidfile {self.pid_path} {absent} and its "
                f"directory {directory} is not writable by this user, so it cannot be "
                f"created; nothing was bound. Make {directory} writable by the user that "
                f"runs the owner"
            )
        return (
            f"refusing to start: the pidfile {self.pid_path} exists but this user cannot "
            f"write it; nothing was bound. Make it writable by the user that runs the "
            f"owner, or remove it"
        )

    def _write_pidfile(self) -> None:
        """Write this process's pid to the pidfile (#3768). The write
        sequence (O_NOFOLLOW, O_NONBLOCK, no O_TRUNC, fstat regular-and-
        single-link, only then ftruncate) is the shared
        `engram_regular_io.write_pidfile` (#3773), also used by the collab
        tools; this write path REFUSES symlinks on purpose, unlike the
        read-side liveness check in `engram_pidfile.recorded_live_pid`.

        A refusal (`NotRegularFile`) becomes OwnerPidfileNotRegular after
        releasing what start() already acquired (the socket and both store
        connections; the accept thread does not exist yet). Any other
        OSError propagates unchanged, except EACCES/EPERM (#4068): an existing
        pidfile this user cannot write becomes OwnerPidfileNotWritable, with
        the same cleanup first."""
        try:
            write_pidfile(self.pid_path, str(os.getpid()).encode("ascii"))
        except NotRegularFile as exc:
            self._cleanup()
            raise OwnerPidfileNotRegular(self._pidfile_refusal_text(exc.st_mode, exc.nlink)) from exc
        except PermissionError as exc:  # EACCES and EPERM
            self._cleanup()
            raise OwnerPidfileNotWritable(self._pidfile_not_writable_text()) from exc

    def _load_read_registry(self, dynamic: bool) -> "rr.Registry":
        """Load the committed template list, classifying each template
        against a DEDICATED short-lived read-only connection to the live
        store (the audit installs an authorizer, so it must never run on
        `_owner_conn` or `_client_read_conn`)."""
        # An unfindable file is handed to the loader as a nonexistent path:
        # it logs once and returns the EMPTY registry (R12).
        path = _find_read_templates_path() or (self.engram_home / (READ_TEMPLATES_FILENAME + ".not-found"))
        schema_conn = None
        loaded = False
        try:
            schema_conn = _connect_store_ro(self.store_path)
            registry = rr.load_registry(path, schema_conn, dynamic=dynamic)
            loaded = True
            return registry
        except Exception as exc:  # fail closed: an unloadable registry is an empty one
            logging.getLogger("engramd_owner").warning(
                "read-template registry load failed (%s: %s); registry is EMPTY",
                type(exc).__name__, exc)
            return rr.EMPTY_REGISTRY
        finally:
            if schema_conn is not None and (not dynamic or not loaded):
                schema_conn.close()

    def check_start_refusals(self) -> None:
        """The refusals `start()` makes before it reads or creates anything,
        in `start()`'s order; raises the same exceptions `start()` raises.
        Pure: no mutation, and the only filesystem accesses are the one `lstat`
        of the pidfile in check 4 and the one `stat` of the store in check 5
        (each check below is documented pure).
        `main()`'s `--preflight` calls exactly this, so the
        installer's up-front check (#3709) is the owner's own logic and a
        refusal that would respawn under a supervisor is caught before
        anything is registered.

        1. `_check_platform_support()`.
        2. #3696: an over-long socket path is refused by name BEFORE the first
           filesystem mutation, so a refusal leaves nothing behind. Byte
           length, shared reason text with the client; the limit is
           per-platform (Darwin's 103 since #3666).
        3. #3666 (Darwin only, no-op elsewhere): pure -- no filesystem access --
           and so also before the first read under engram_home and the first
           mutation (mkdir).
        4. #3768: the pidfile path, when it exists, must be a regular file with
           one link: a FIFO, symlink, directory or multiply-hard-linked file is
           refused by name (`OwnerPidfileNotRegular`, exit 4 from `main()`)
           before anything is bound. Here, and not only in `start()`, because
           launchd has no per-exit-code retry exclusion: the installer's
           `--preflight` must refuse what would otherwise respawn every
           throttle interval forever (#3709). One `lstat`, which does not
           follow, so a symlink counts; a missing path (or home) is the normal
           fresh start and passes, which is what makes this safe before mkdir.
           The race between this check and the write is closed in
           `_write_pidfile`, which keeps its own checks.
           #4068: a regular pidfile this user cannot write (`os.access`,
           pure) is refused by name too, `OwnerPidfileNotWritable`, same exit.
           #4068: an ABSENT pidfile whose directory this user cannot write or
           search (`os.access(W_OK | X_OK)`, the predicate the write meets) is
           refused too, but ONLY where start() would actually reach the pidfile
           write: `_refuse_absent_pidfile_in_unwritable_dir` walks the refusals
           start() makes first (setlimit, dynamic flag, maintenance lock
           directory, store schema gate) and lets each keep its own name, so the
           no-store layout still gets `OwnerStoreBehindSchema` from both paths.
           Why preflight must match start() here: launchd restarts every
           non-zero exit, refusals included, every ThrottleInterval, so a
           preflight that passes where start() then exits 4 loops forever.
           The parity rule (preflight raises the exception class start() raises,
           or both pass) is pinned per layout by
           tests/test_engramd_owner_pidfile_identity_4068.py, cell 3f; the order is
           mirrored by hand, and that cell is what catches the next drift.
        5. #3785: the store path (<ENGRAM_HOME>/knowledge.db), when it exists,
           must be a regular file: a FIFO, directory, socket or device is
           refused by name (`OwnerStorePathNotRegular`, exit 4 from `main()`),
           for the same no-per-exit-code-retry reason as check 4. Runs even
           when the pidfile is absent. One `stat` (follows symlinks, does not
           block on a FIFO) through `_refuse_non_regular_store`, the very
           helper `_connect_store_ro` uses; a missing store or home passes.

        The installer runs `--preflight` with the INSTALLER'S environment, not
        launchd's (#3780). That is safe today because every Darwin-arm
        predicate here is stdlib or uses an absolute path. A future
        PATH-dependent predicate would diverge silently: the preflight would
        pass while the launchd-run owner refused with exit 1 every 60 s
        (ThrottleInterval). So the predicates in this method must stay
        independent of the environment."""
        self._check_platform_support()
        too_long = ec.socket_path_too_long_reason(self.socket_path)
        if too_long is not None:
            raise OwnerSocketPathTooLong(too_long)
        self._check_darwin_home_not_tcc_protected()
        try:
            pid_stat = os.lstat(self.pid_path)
        except FileNotFoundError:
            pid_stat = None  # fresh start: fall through to check 5, do not return
        # A hard-linked regular file is refused too: writing it would rewrite
        # another name's content.
        if pid_stat is not None and (not stat.S_ISREG(pid_stat.st_mode) or pid_stat.st_nlink > 1):
            raise OwnerPidfileNotRegular(
                self._pidfile_refusal_text(pid_stat.st_mode, pid_stat.st_nlink))
        # #4068: an existing regular pidfile this user cannot write is refused by
        # name too (the write would meet EACCES). `os.access(W_OK)` is access(2): it
        # opens nothing, so it cannot create, truncate or block; pure like the lstat.
        if pid_stat is not None and not os.access(self.pid_path, os.W_OK):
            raise OwnerPidfileNotWritable(self._pidfile_not_writable_text())
        _refuse_non_regular_store(self.store_path)
        if pid_stat is None:
            self._refuse_absent_pidfile_in_unwritable_dir()

    def _refuse_absent_pidfile_in_unwritable_dir(self) -> None:
        """#4068: the absent-pidfile arm of `check_start_refusals`. No-op unless the
        pidfile's directory exists and this user cannot write and search it
        (`os.access(W_OK | X_OK)`: pure, the predicate `_write_pidfile` meets). When it
        is, start() would exit 4 at the pidfile write, so preflight must refuse
        too -- but only after the refusals start() makes BEFORE that write, in start()'s
        order, so each keeps its own name: setlimit, the dynamic-template flag, the
        maintenance lock directory (cannot be created in this directory), then the store
        schema gate (the only non-pure step: a read-only probe, run only on this already-
        failing path). A refusal the live process can still hit but preflight cannot see
        (another owner holding the lock) is left to start(), as before. So is a planted
        lock path (a symlink or a foreign-owned directory): start() refuses it under its
        own name, and it is not mirrored here."""
        directory = os.path.dirname(str(self.pid_path)) or "."
        if not os.path.isdir(directory) or os.access(directory, os.W_OK | os.X_OK):
            return
        _require_sqlite_setlimit()
        rr.resolve_dynamic_flag(os.environ, _read_install_tier(self.engram_home))
        if os.path.lexists(self.store_path):
            try:
                import engram_core
            except ImportError:
                engram_core = None  # the schema gate below refuses it by name
            if engram_core is not None:
                lock_path = engram_core.store_maint_lock_path(str(self.store_path))
                if not os.path.lexists(lock_path):
                    raise OwnerStoreLockDirUnusable(
                        f"refusing to start: the maintenance lock directory {lock_path} does not "
                        f"exist and its directory {directory} is not writable by this user, so it "
                        f"cannot be created; nothing was created or bound. Make {directory} writable "
                        f"by this account, then start the owner again."
                    )
        _require_store_schema_current(self.store_path)
        raise OwnerPidfileNotWritable(self._pidfile_not_writable_text())

    def _check_platform_support(self) -> None:
        """Refuse to start rather than silently degrade the permission
        layer on a platform/toolchain this build cannot secure (#3194,
        design doc §2.2's posture -- "the fallback on an unrecognised
        platform is to REFUSE TO START, never to skip the check" --
        extended here to the ACL-strip requirement of §2.1). This build
        implements the Linux arm (#3194) and the Darwin arm (#3666), chosen
        by `_owner_arm()` (#3708). Any other platform, a Linux seat missing
        `os.getxattr`, `os.removexattr` or socket.SO_PEERCRED, or a Darwin
        seat missing
        socket.LOCAL_PEERCRED, `/bin/chmod` or `/dev/fd` refuses here rather
        than starting with a silently-unenforced permission layer.

        The checks live in the module-level
        `platform_unsupported_reason()` (#3292) -- the one definition the
        test suite's `requires_linux_owner` marker also keys on, so the
        refusal and the skip cannot disagree."""
        reason = platform_unsupported_reason()
        if reason is not None:
            raise OwnerPermissionUnsupported(reason)

    def _check_darwin_home_not_tcc_protected(self) -> None:
        """Darwin only (#3666, design doc §2.5): refuse an ENGRAM_HOME under
        ~/Documents, ~/Desktop or ~/Downloads. A heuristic prefix list, NOT a
        TCC query (see DARWIN_TCC_PROTECTED_HOME_FOLDERS): probing those
        folders would itself raise a consent dialog. Compared lexically and
        case-insensitively (the default volume is case-insensitive), with no
        filesystem access and no symlink resolution -- resolving a path inside
        a protected folder is exactly the access this check exists to avoid."""
        if _owner_arm() != "darwin":
            return
        home_parts = [p.casefold() for p in Path.home().parts]
        parts = [p.casefold() for p in self.engram_home.parts]
        for folder in DARWIN_TCC_PROTECTED_HOME_FOLDERS:
            prefix = home_parts + [folder.casefold()]
            if parts[: len(prefix)] == prefix:
                raise OwnerHomeTccProtected(
                    f"refusing to start: ENGRAM_HOME {self.engram_home} is "
                    f"under ~/{folder}, a folder macOS TCC protects by "
                    f"default; an owner started without a user at the screen "
                    f"would block forever on a consent dialog nobody can "
                    f"answer. Grant the owner's python Full Disk Access, or "
                    f"move ENGRAM_HOME out of ~/Documents, ~/Desktop and "
                    f"~/Downloads. (This is a heuristic folder list, not a "
                    f"TCC query -- probing would raise the dialog.)"
                )

    def _check_stale_socket_or_raise(self) -> None:
        """Contract items 1+2 (liveness / staleness) plus #3194's §2.4
        safety check, all keyed off ONE `os.lstat()` -- deliberately
        `lstat`, not `stat`: this must see whether the path ITSELF is a
        symlink, not what it points to (a `stat`-based check would follow
        the symlink and inspect the WRONG object).

        A live owner -> OwnerAlreadyRunning, nothing touched. A dead
        owner's stale plain socket -> unlinked, so a restart is never
        blocked forever (contract item 2). Anything else at the path (a
        symlink, or a non-socket file) -> OwnerStalePathUnsafe, and
        nothing is unlinked -- unlink-then-bind through an unknown object
        is exactly the file-overwrite primitive design doc §2.4 forbids.
        """
        try:
            st = os.lstat(self.socket_path)
        except OSError:
            return  # nothing at the path -- ordinary fresh start

        if self._recorded_pid_is_alive():
            raise OwnerAlreadyRunning(
                f"a live engramd owner already holds {self.socket_path} "
                f"-- refusing to start a second owner for this seat; "
                f"the existing owner is unaffected"
            )

        if stat.S_ISLNK(st.st_mode):
            raise OwnerStalePathUnsafe(
                f"refusing to start: {self.socket_path} is a symlink, not "
                f"a plain socket file -- unlinking and binding through it "
                f"could write anywhere the symlink points (design doc "
                f"§2.4); remove it by hand if you are certain it is safe "
                f"to discard"
            )
        if not stat.S_ISSOCK(st.st_mode):
            raise OwnerStalePathUnsafe(
                f"refusing to start: {self.socket_path} exists and is not "
                f"a socket (mode {stat.S_IMODE(st.st_mode):#o}) -- "
                f"refusing to unlink and overwrite an object of unknown "
                f"provenance (design doc §2.4); remove it by hand if you "
                f"are certain it is safe to discard"
            )
        # A genuine stale socket left by a crashed/killed owner (contract
        # item 2) -- detect it (dead PID) and replace it, never refuse
        # forever.
        try:
            self.socket_path.unlink()
        except OSError:
            pass

    def _harden_run_dir(self) -> None:
        """Create (or re-secure) the socket's parent directory, `run/`,
        0700 with no ACL entries (#3194, design doc §2.1 + Borges's
        issue-#3194 ruling). Runs on EVERY start(), not just
        first-creation.

        A fresh subdirectory of $ENGRAM_HOME still inherits $ENGRAM_HOME's
        own POSIX default ACL on this fleet's hosts, even after `chmod
        0700` -- `chmod` only affects the ACCESS ACL/mode, not an
        inherited DEFAULT ACL, and the default ACL survives and would
        apply to the socket file created inside (measured directly by the
        dispatching agent; see issue #3194's comment thread). Removing the
        `system.posix_acl_access` and `system.posix_acl_default` xattrs
        (#4929; `setfacl -b` before that) strips BOTH the access-ACL's
        named entries and the inherited default ACL, leaving only the
        standard user/group/other mode-bit entries (also measured there).

        `os.umask(0o077)` is set explicitly around the directory creation
        rather than relying on whatever the process's current umask
        happens to be -- an inherited umask is a setting some other part
        of the process could have changed (design doc §2.1).

        PARENT-SYMLINK REFUSAL, SAME-FD MUTATION (#3194, Mira's security
        review on #3201's exact head 18cd14b2 -- a REAL, live-reproduced
        blocker, not a theoretical one; Borges's designer ruling on the
        same issue thread): the ORIGINAL round-1 code called
        `run_dir.mkdir(parents=True, exist_ok=True)` then `run_dir.chmod()`
        then `setfacl -b <path>` as three SEPARATE, path-based operations.
        `Path.mkdir(exist_ok=True)`'s existence check FOLLOWS symlinks
        (`is_dir()` returns True for a symlink pointing at a real
        directory), so a pre-existing `run -> /some/other/dir` symlink
        silently satisfied it and let `chmod`/`setfacl -b` mutate whatever
        `run` pointed at -- Mira's own fixture (`home/run -> outside`,
        outside mode 0755) demonstrated `start()` succeeding, `outside`
        being chmod'd 0700, and the socket binding inside it. This is the
        exact file-overwrite/redirect-primitive class of risk design doc
        SS2.4 names for the socket file itself, extended here to its
        PARENT directory, which the original build never guarded.

        Borges's ruling, implemented below: open the directory with
        `os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)` -- a SINGLE,
        atomic-at-the-kernel-level operation that refuses (`OSError`,
        measured as `ENOTDIR` on this seat's Linux, not `ELOOP` -- both
        are refusals, caught generically) to open a symlink at all, never
        silently following it. Every subsequent mutation
        (ownership check via `os.fstat`, mode via `os.fchmod`, ACL-strip
        via `os.removexattr(fd, ...)` -- since #4929; it was `setfacl -b
        /proc/self/fd/<fd>`, the Linux fd-relative-path trick for tools
        that only take a path argument -- both operate on the FD'S
        target, not on whatever the original path string re-resolves
        to) goes through
        this SAME fd, never re-resolving the path string again. A
        directory that does not yet exist is `mkdir()`'d fresh first (so
        we know we created it, hence own it) before this same open+fstat+
        fchmod+ACL-strip sequence re-secures it -- re-securing is not
        skipped just because we made it ourselves this call, matching the
        "runs on EVERY start()" posture above. `FileExistsError` from that
        `mkdir()` is the normal "already there from a prior start()"
        case, not an error.

        NON-OWNED REFUSAL (Borges's ruling, third clause): for a
        directory that already existed (not created fresh by this call),
        `os.fstat(fd).st_uid` must equal this process's own uid -- refuse
        rather than harden a directory some other identity created,
        mirroring the same "don't touch what you don't know the
        provenance of" posture as the stale-socket check.

        RESIDUAL RISK, NAMED RATHER THAN CLAIMED CLOSED (Borges's ruling,
        explicit and deliberate, NOT a gap to close in this unit): the
        `mkdir()`-then-`open(O_NOFOLLOW)` sequence for a FRESH directory
        still has a small window between "nothing there" and "we hold an
        fd" in which a concurrent writer with access to $ENGRAM_HOME could
        swap in a symlink (out of design doc SS2.0's excluded "hostile
        process at the owner's own uid" case, but potentially in-scope if
        some OTHER identity can write there -- Mira measured her own
        $ENGRAM_HOME carries a named operator ACL entry with rwx; the
        premise this ruling rests on is that ONLY the owning uid and
        that operator account can write $ENGRAM_HOME on this fleet, and it can already
        replace `knowledge.db` directly, so it is not a NEW privilege
        this gap would grant). Peer-credential checking still refuses a
        foreign uid wherever the socket ends up bound, regardless of this
        race. Closing the race fully would need the caller's OWN uid
        verified via a different mechanism entirely (client-side
        verification of the server's peer uid) if any seat's
        $ENGRAM_HOME is ever writable by a THIRD identity -- explicitly
        out of scope for this unit."""
        run_dir = self.socket_path.parent

        old_umask = os.umask(0o077)
        try:
            try:
                run_dir.mkdir(parents=True)
                created_fresh = True
            except FileExistsError:
                created_fresh = False
        finally:
            os.umask(old_umask)

        try:
            fd = os.open(str(run_dir), os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise OwnerStalePathUnsafe(
                f"refusing to start: {run_dir} could not be opened as a "
                f"plain directory ({exc}) -- it may be a symlink or "
                f"another non-directory object; remove it by hand if you "
                f"are certain it is safe to discard"
            ) from exc

        try:
            if not created_fresh:
                owner_uid = os.fstat(fd).st_uid
                if owner_uid != os.getuid():
                    raise OwnerStalePathUnsafe(
                        f"refusing to start: {run_dir} exists but is "
                        f"owned by uid {owner_uid}, not this process's "
                        f"uid {os.getuid()} -- refusing to harden a "
                        f"directory this process doesn't own"
                    )
            os.fchmod(fd, RUN_DIR_MODE)
            if _owner_arm() == "darwin":
                # #3666: the Darwin strip + fd-based read-back; the finally
                # below still closes fd. The Linux arm (xattr strip, #4929) follows.
                self._strip_run_dir_acl_darwin(fd, run_dir)
                return
            # #4929: strip BOTH ACL xattrs through the open fd (no setfacl).
            # ENODATA = nothing there; ENOTSUP = this filesystem has no ACLs.
            for xname in _ACL_XATTR_NAMES:
                try:
                    os.removexattr(fd, xname)
                except OSError as exc:
                    if exc.errno in _ACL_ABSENT_ERRNOS:
                        continue
                    raise OwnerPermissionUnsupported(
                        f"refusing to start: `os.removexattr` of {xname} on "
                        f"{run_dir} (via its open fd, never by re-resolving "
                        f"the path) failed with {_errno_name(exc)} "
                        f"({exc.strerror})"
                    ) from exc
            # #3698: trust the strip only after reading it back, through the
            # SAME fd (never the path), before the fd is closed. A remove that
            # returns success is not evidence of a strip (#4929: a second
            # remove on a clean dir also raises nothing).
            notsup: list[str] = []
            leftovers = _acl_leftovers(_read_acl_entries(fd, run_dir, notsup=notsup))
            if leftovers:
                shown = leftovers[:_ACL_LEFTOVER_LIST_MAX]
                rest = len(leftovers) - len(shown)
                more = f" (and {rest} more)" if rest else ""
                raise OwnerAclNotStripped(
                    f"refusing to start: {run_dir} still carries leftover ACL "
                    f"entries after the xattr strip (read back via its open fd): "
                    f"{'; '.join(shown)}{more}"
                )
            if len(set(notsup)) == len(_ACL_XATTR_NAMES):
                logging.getLogger("engramd_owner").warning(
                    "run/ filesystem has no POSIX ACL support (ENOTSUP on both "
                    "ACL xattrs of %s): no ACL can be set there, so the mode "
                    "bits decide alone",
                    run_dir,
                )
        finally:
            os.close(fd)

    def _strip_run_dir_acl_darwin(self, fd: int, run_dir: Path) -> None:
        """Darwin arm of the `run/` ACL strip (#3666, design doc §2.1 + §2.5).

        `/bin/chmod -N /dev/fd/<fd>` with the fd passed via `pass_fds`: the
        strip acts on the fd's TARGET, not on whatever the path names now
        (swap control measured in §2.5). Then the ACL is READ BACK through the
        same fd -- never the path, so a swap between strip and read-back
        cannot show a clean read for a different directory -- and any entry
        left over refuses the start. `chmod -N` exiting 0 is not evidence the
        strip worked, just as a successful `os.removexattr` is not on the Linux
        arm, which reads its strip back the same way (#3698, #4929)."""
        try:
            proc = subprocess.run(
                [DARWIN_CHMOD, "-N", f"{DARWIN_DEV_FD}/{fd}"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                pass_fds=[fd],
            )
        except subprocess.TimeoutExpired as exc:
            # A hung strip is a refusal with a named reason, not a bare
            # traceback out of _harden_run_dir (still fail-closed either way).
            raise OwnerPermissionUnsupported(
                f"refusing to start: `chmod -N` on {run_dir} did not finish "
                f"within {exc.timeout}s"
            ) from exc
        if proc.returncode != 0:
            raise OwnerPermissionUnsupported(
                f"refusing to start: `chmod -N` on {run_dir} (via its open "
                f"fd, never by re-resolving the path) failed (exit "
                f"{proc.returncode}): {proc.stderr.strip()}"
            )
        leftover = _darwin_acl_entries_via_fd(fd)
        if leftover:
            raise OwnerAclNotStripped(
                f"refusing to start: ACL read-back on {run_dir} (through the "
                f"same open fd) still shows {len(leftover)} entr"
                f"{'y' if len(leftover) == 1 else 'ies'} after `chmod -N` "
                f"reported success: {'; '.join(leftover)}"
            )
        # The security argument rests on the MODE as well as the ACL: read it
        # back through the same fd too. Measured on macOS 26.6.2: `chmod -N`
        # leaves mode bits alone (0700 stays 0700, 0755 stays 0755), so this
        # holds today; it refuses if a strip ever widens the mode.
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        if mode != RUN_DIR_MODE:
            raise OwnerAclNotStripped(
                f"refusing to start: {run_dir} reads mode {oct(mode)} after "
                f"the ACL strip, expected {oct(RUN_DIR_MODE)}"
            )

    def _bind_socket_or_raise(self) -> None:
        """bind() the listening socket, translating the double-launch
        race (#3194, #3152 item 3) into the same handled OwnerAlreadyRunning
        path a pre-check refusal would take, instead of letting a raw
        OSError propagate. The pre-bind liveness check in
        `_check_stale_socket_or_raise()` can pass and then lose to a
        concurrent process that binds first -- measured directly (issue
        #3194): on this fleet's Python/Linux, binding an AF_UNIX socket to
        a path another socket already bound raises OSError with
        errno == errno.EADDRINUSE, not a different exception type.

        Any OTHER errno re-raises unchanged -- this must not swallow a
        genuinely different bind failure (e.g. a permissions error, or an
        out-of-space error)."""
        assert self._server is not None
        try:
            self._server.bind(str(self.socket_path))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise OwnerAlreadyRunning(
                    f"lost the bind() race for {self.socket_path} to a "
                    f"concurrent owner -- refusing to start a second "
                    f"owner for this seat; the winner is unaffected"
                ) from exc
            raise

    def _handle_signal(self, signum, frame) -> None:
        # #4282: while start() runs, only record the request; start() runs the one stop() when it is done.
        if self._starting:
            self._stop_requested.set()
            return
        self.stop()

    def stop(self) -> None:
        """Clean shutdown (contract item 6): stop accepting new
        connections, remove the socket and pidfile (each gated on this
        process actually owning them), close the store connection. After
        this returns, a client's connect() against the now-removed socket
        path gets Unavailable, not a hang. The publish thread's stop flag (#5100) is set first of all; the
        join of that thread is in `_cleanup`, before the lock is taken. Shutdown bound when a publish build does
        not end: `_publish_join_timeout_s` (30 s) PLUS `_publish_stuck_lock_wait_s` (5 s) for `_owner_lock`, after
        which the connections are parked, not closed, and the rest of the cleanup runs; if the lock is got within
        that wait (the build is not reading the store) they are closed. When the publish thread
        ended, the lock wait is unbounded as it always was (an in-flight request holding `_owner_lock`).

        #5579: the accept loop is woken at once. After the cleanup, stop() waits up to STOP_ANSWER_GRACE_S
        for busy handlers, so that a request in progress still gets its reply. A stop() entered again on a
        thread that is already inside stop() (a second signal) returns at once."""
        ident = threading.get_ident()
        if ident in self._stopping_threads:
            return
        try:
            self._stopping_threads.add(ident)
            self._publish_stop.set()
            self._shutdown.set()
            if self._wake_w is not None:
                try:
                    self._wake_w.send(b"\0")
                except OSError:
                    pass  # the accept loop's wait timeout is the fallback
            if self._accept_thread is not None:
                self._accept_thread.join(timeout=self.accept_poll_interval + 2.0)
                if not self._accept_thread.is_alive():
                    self._close_wake_pair()
            self._lockwait.stop()  # #4234: final rollup flush; never raises
            # Release every idle handler (#3678); a busy one exits after its request, when it
            # sees _shutdown in _next_connection(). The tokens go in under the same lock that
            # zeroes `_idle`: a handler whose idle timeout fires in between then finds a token
            # waiting and takes it, rather than decrementing `_idle` below zero and leaving a
            # stray token behind.
            with self._handoff_lock:
                idle, self._idle = self._idle, 0
                for _ in range(idle):
                    self._jobs.put(None)
            self._cleanup()
            self._wait_for_busy_handlers()
        finally:
            self._stopping_threads.discard(ident)

    def _wait_for_busy_handlers(self) -> None:
        """Wait until no handler is busy, at most STOP_ANSWER_GRACE_S. `_busy` is read WITHOUT a lock:
        stop() runs in the signal handler, which may have interrupted a holder of it."""
        ends = time.monotonic() + STOP_ANSWER_GRACE_S
        while self._busy > 0 and time.monotonic() < ends:
            time.sleep(STOP_ANSWER_POLL_S)

    def _close_wake_pair(self) -> None:
        for end in (self._wake_r, self._wake_w):
            if end is not None:
                end.close()

    def _cleanup(self) -> None:
        """Close the listening socket, remove the pidfile and the socket path (each only if this process's),
        end the publish thread, close or park the store connections under `_owner_lock` (waiting for a write
        or snapshot that holds it), and release the maintenance lock last. Does not wait for handlers to
        send their replies; `stop()` does that afterwards."""
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        # PID_PATH: unlinked ONLY on confirmed identity (content == this pid),
        # by the one rule in engram_pidfile.classify_own_pidfile, shared with
        # the surface daemon's cleanup (#4068): a delayed signal after a newer
        # instance wrote its own pidfile, an empty file caught mid-write, an
        # unreadable or garbage file, a symlink, a FIFO or a hard link are all
        # left alone, and each says so once.
        status, reason = engram_pidfile.classify_own_pidfile(self.pid_path)
        if status == engram_pidfile.PIDFILE_OURS:
            try:
                self.pid_path.unlink()
            except FileNotFoundError:
                pass
        elif status != engram_pidfile.PIDFILE_ABSENT:
            logging.getLogger("engramd_owner").warning(
                "pidfile %s %s; leaving it alone", self.pid_path, reason)
        # SOCKET_PATH: removed only if THIS process actually bound it
        # (_bound_socket) -- independent of pidfile identity, same
        # reasoning as engram-surface-daemon.py's #2713 fix: a pidfile-
        # identity-only guard can delete a DIFFERENT, actually-live
        # holder's socket on a seat where two owners' lifecycles overlap.
        if self._bound_socket:
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass
        # #5100 slice 3: the publish thread ends (or the join times out) BEFORE the lock below is taken, so this
        # thread never holds the lock while waiting for a thread that waits for it. A thread that did not end
        # may be mid-read on `_owner_conn`, which it does only under `_owner_lock` (#5514): see below. This method
        # never takes `_publish_build_mutex`.
        self._stop_publish_thread()
        # #3152 item 1, folded into this build for BOTH connections:
        # close under the SAME lock _handle_snapshot() holds during
        # .backup() -- acquiring it here BLOCKS until any in-flight
        # snapshot's critical section has finished, so a .stop() (signal-
        # triggered or direct) can never close a connection out from
        # under a running backup(); it waits for it, then closes. No
        # in-flight _handle_snapshot() call can race this close.
        # Normal case (the publish thread ended): the lock is waited for without a bound, exactly as before. If the
        # join timed out, a build may still hold the lock: wait at most `_publish_stuck_lock_wait_s`. Got: no build is
        # reading, and none will touch the connection again (the stop flag is checked under the lock), so they are
        # closed (parked only when displaced). Not got: park both connections WITHOUT the lock (a read that is still
        # running keeps its own reference) and carry on. The real
        # shutdown bound is then the join timeout plus that lock wait; with a thread that ended, it is, as before,
        # however long an in-flight request holds `_owner_lock`.
        if not self._publish_stuck:
            with self._owner_lock:
                self._close_store_connections_locked()
        elif self._owner_lock.acquire(timeout=self._publish_stuck_lock_wait_s):
            try:
                had_conn = self._owner_conn is not None
                self._close_store_connections_locked()
                if had_conn and not self._displaced:
                    self._publish_stuck_conns_closed = True
            finally:
                self._owner_lock.release()
        else:
            logging.getLogger("engramd_owner").error(
                "the snapshot publish thread did not end and the owner lock is still held after %.1f s; parking the "
                "store connections instead of closing them", self._publish_stuck_lock_wait_s)
            # The displacement check reads /proc and stats paths: it needs neither a connection nor the lock, so it
            # still runs here, and a store displaced AND stuck makes main() exit EXIT_DISPLACED, not 0.
            if not self._displaced:
                try:
                    engram_walguard.assert_not_displaced(str(self.store_path))
                except engram_walguard.SubstrateDisplaced as exc:
                    self._displaced = True
                    _stderr_line(f"[engramd] substrate displaced detected at shutdown: {exc}")
            for conn in (self._owner_conn, self._client_read_conn):
                if conn is not None:
                    _DISPLACED_CONNECTIONS_KEEPALIVE.append(conn)
            self._owner_conn = None
            self._client_read_conn = None
            self._retire_tool_read_conn(park=True)  # #5297: the two lanes' connections, parked with the other two
        self._client_read_gate = None
        # #3882: the maintenance lock goes LAST -- after both connections are closed, so a repair tool that
        # takes it next never meets an open owner connection. NOT on a displaced substrate or after a stuck publish build: there the two
        # connections are parked still OPEN, or an old publish thread is still writing files (which must not run beside
        # a next owner), so the lock stays held and the kernel drops the flock
        # when main() ends the process with os._exit (EXIT_DISPLACED if displaced, 0 for a stuck publish build). (_cleanup() is also called before
        # raising, by the pidfile refusal in _write_pidfile and by start()'s failure handler once connections
        # are open; in both, start()'s handler releases the lock only when the owner is NOT displaced.) An embedder or test that calls stop() on a displaced owner and keeps
        # running holds the lock until the process exits, so the next repair tool refuses until then.
        if not self._displaced and not self._publish_stuck:
            self._release_maint_lock()

    def _close_store_connections_locked(self) -> None:
        """The connection shutdown of `_cleanup`, called with `_owner_lock` HELD: close both connections, or park
        them (displaced substrate) so they are never closed. A publish thread that did not end does not change
        this: it touches the connection only under this lock, and after the stop flag not at all (#5514)."""
        if not self._displaced and self._owner_conn is not None:
            # #3240 item 3: an owner displaced but never asked for a
            # store operation must not take the clean-close path just
            # because no request tripped the guard. Check once here.
            try:
                engram_walguard.assert_not_displaced(str(self.store_path))
            except engram_walguard.SubstrateDisplaced as exc:
                self._displaced = True
                _stderr_line(f"[engramd] substrate displaced detected at shutdown: {exc}")
        if self._displaced:
            # #3240 item 2: displaced substrate -- NEVER close. Park the
            # connections in the module-level keepalive list: dropping
            # the references would let GC (or interpreter finalization)
            # close them, and the last close checkpoints an orphan WAL
            # over newer data. main() then ends the process with os._exit so finalization cannot run:
            # EXIT_DISPLACED (main() reads the flag).
            for conn in (self._owner_conn, self._client_read_conn):
                if conn is not None:
                    _DISPLACED_CONNECTIONS_KEEPALIVE.append(conn)
            self._owner_conn = None
            self._client_read_conn = None
        if self._owner_conn is not None:
            try:
                self._owner_conn.close()
            except sqlite3.Error:
                pass
            self._owner_conn = None
        if self._client_read_conn is not None:
            try:
                self._client_read_conn.close()
            except sqlite3.Error:
                pass
            self._client_read_conn = None
        # #5297: the two tool-read connections are closed (or parked, when displaced) with the other two.
        self._retire_tool_read_conn(park=self._displaced)

    def wait_forever(self) -> None:
        """Block the calling thread until shutdown (a signal, or .stop()
        called from elsewhere). Used by the __main__ entry point below;
        tests call .stop() directly instead of relying on signal delivery
        (see the owner_running fixture's own docstring for why)."""
        while not self._shutdown.is_set():
            self._shutdown.wait(timeout=1.0)

    def _recorded_pid_is_alive(self) -> bool:
        """Delegates to engram_pidfile.recorded_pid_is_alive() -- the single
        source shared with engram-surface-daemon.py (#3240 item 1): a
        recorded pid counts as alive only if that process could have
        written the pidfile (not merely any live process that reused the
        pid). False for a missing/unreadable/garbage pidfile."""
        return engram_pidfile.recorded_pid_is_alive(
            self.pid_path, program_marker=_PIDFILE_PROGRAM_MARKER
        )

    # -- accept loop ------------------------------------------------------

    def _accept_loop(self) -> None:
        assert self._server is not None
        listener = self._server
        last_logged = None  # when the current run of accept() failures was last logged; None = no run
        unlogged = 0
        with self._selector as selector:  # made and registered by start(); closed on every exit
            while not self._shutdown.is_set():
                ready = selector.select(self.accept_poll_interval)
                if self._shutdown.is_set():
                    break  # stop wins: a queued connection is closed unread with the listener
                if listener.fileno() == -1:
                    break  # closed under the loop: a selector drops such a socket without an event
                if not any(key.fileobj is listener for key, _events in ready):
                    continue
                try:
                    conn, _addr = self._server.accept()
                except socket.timeout:  # the client went away between the wait and accept()
                    continue
                except OSError as exc:  # EMFILE, ECONNABORTED: the owner stays up, so it goes on
                    if self._shutdown.is_set() or listener.fileno() == -1:
                        break
                    now = time.monotonic()
                    if last_logged is None or now - last_logged >= ACCEPT_ERROR_LOG_INTERVAL_S:
                        logging.getLogger("engramd_owner").error(
                            "accept() failed (%s: %s); trying again (%d not logged since the last line)",
                            type(exc).__name__, exc, unlogged)
                        last_logged, unlogged = now, 0
                    else:
                        unlogged += 1
                    # A full descriptor table leaves the listener readable: wait, so as not to spin.
                    self._shutdown.wait(self.accept_poll_interval)
                    continue
                last_logged, unlogged = None, 0
                self._dispatch_connection(conn)

    def _dispatch_connection(self, conn: socket.socket) -> None:
        """Give `conn` to an idle handler if there is one, else start a new handler.
        Never queues a connection behind a busy handler (#3678)."""
        with self._handoff_lock:
            self._busy += 1  # here, not in the worker: stop() must see a connection no handler has started
            if self._idle > 0:
                self._idle -= 1
                self._jobs.put(conn)
                return
        try:
            threading.Thread(
                target=self._worker, args=(conn,),
                name=f"{WORKER_THREAD_PREFIX}-{next(self._worker_seq)}", daemon=True,
            ).start()
        except Exception as exc:
            with self._handoff_lock:
                self._busy -= 1
            conn.close()
            logging.getLogger("engramd_owner").error(
                "could not start a handler thread (%s: %s); the connection was closed", type(exc).__name__, exc)

    def _worker(self, conn: "socket.socket | None") -> None:
        """Serve `conn`, then wait for the next connection; exit on stop() or when idle
        past `idle_worker_timeout` while more than `idle_worker_cap` handlers are idle."""
        while conn is not None:
            try:
                self._handle_connection(conn)
            except Exception:  # _handle_connection maps its own failures; keep the handler alive
                logging.getLogger("engramd_owner").error(
                    "unexpected exception in a connection handler", exc_info=True)
            finally:
                with self._handoff_lock:
                    self._busy -= 1
            conn = self._next_connection()

    def _next_connection(self) -> "socket.socket | None":
        with self._handoff_lock:
            if self._shutdown.is_set():
                return None
            self._idle += 1
        while True:
            try:
                return self._jobs.get(timeout=self.idle_worker_timeout)  # None = stop()
            except queue.Empty:
                pass
            with self._handoff_lock:
                if not self._jobs.empty():
                    # Handed a connection between the timeout and taking the lock: the
                    # accept loop already counted this handler as busy.
                    return self._jobs.get_nowait()
                if self._shutdown.is_set() or self._idle > self.idle_worker_cap:
                    self._idle -= 1
                    return None

    def _check_peer_credentials(self, conn: socket.socket) -> dict | None:
        """Peer-credential check (#3194, design doc §2.2): defence in
        depth, on EVERY accept()ed connection, independent of whether the
        peer ever sends well-formed JSON. Returns a §2.3 rejection wire
        dict if the peer must be refused, or None to proceed.

        Parses the SO_PEERCRED buffer with `struct.unpack_from` --
        NEVER by slicing. This is the load-bearing requirement: a slice
        form (`int.from_bytes(raw[4:8], "little")`) silently decodes a
        too-short buffer to 0 (read as uid 0) with no error, whereas
        `unpack_from` RAISES on a short buffer (contract test 2's
        discrimination mutation targets exactly this parse form, per
        design doc §2.2/§5 test 2).

        The arm is `_owner_arm()` (#3708), not the presence of an attribute:
        darwin runs the LOCAL_PEERCRED check (#3666); linux runs this
        SO_PEERCRED check and REFUSES if `socket.SO_PEERCRED` is absent --
        never falling through to the Darwin check; any other platform
        REFUSES. The check never no-ops."""
        arm = _owner_arm()
        if arm == "darwin":
            return self._check_peer_credentials_darwin(conn)
        if arm != "linux":
            raise OwnerPermissionUnsupported(
                f"refusing to check peer credentials: no peer-credential "
                f"check exists for platform.system() == {platform.system()!r}"
            )
        if not hasattr(socket, "SO_PEERCRED"):
            raise OwnerPermissionUnsupported(
                "refusing to check peer credentials: this Linux Python/OS "
                "build has no socket.SO_PEERCRED"
            )
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED_STRUCT_SIZE)
        _peer_pid, peer_uid, _peer_gid = struct.unpack_from(PEERCRED_STRUCT_FORMAT, raw)
        own_uid = os.getuid()

        if peer_uid != own_uid:
            return {
                "status": "rejected",
                "reason": "peer_identity",
                "detail": f"connecting uid {peer_uid} is not this owner's uid {own_uid}",
                "remedy": "connect to the socket under your own $ENGRAM_HOME",
            }
        # Defence in depth (design doc §2.2): a peer uid of 0 is rejected
        # unless the owner itself runs as root. Given the mismatch rule
        # above, this clause changes NO outcome in any owner configuration
        # today -- a non-root owner already rejected uid 0 as a mismatch
        # (the branch above already returned), and a root owner accepts
        # uid 0 under both rules. Kept as defence-in-depth against a
        # future weakening of the mismatch rule; deliberately NOT claimed
        # to discriminate -- design doc §5 test 3 is explicitly "a
        # property check, not a discriminating test", and no mutation is
        # invented for it here.
        if peer_uid == 0 and own_uid != 0:
            return {
                "status": "rejected",
                "reason": "peer_identity",
                "detail": f"connecting uid {peer_uid} is not this owner's uid {own_uid}",
                "remedy": "connect to the socket under your own $ENGRAM_HOME",
            }
        return None

    def _refused_peer_uids(self, conn: socket.socket) -> tuple:
        """(peer_uid, owner_uid) for the refusal log (#3845). Re-reads the kernel
        credentials, so `_check_peer_credentials` keeps returning only the wire dict.
        peer_uid is None if the re-read fails; this never raises."""
        own_uid = os.getuid()
        try:
            if _owner_arm() == "darwin":
                raw = conn.getsockopt(SOL_LOCAL, socket.LOCAL_PEERCRED, DARWIN_PEERCRED_STRUCT_SIZE)
                return struct.unpack_from(DARWIN_PEERCRED_STRUCT_FORMAT, raw)[1], own_uid
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED_STRUCT_SIZE)
            return struct.unpack_from(PEERCRED_STRUCT_FORMAT, raw)[1], own_uid
        except Exception:
            return None, own_uid

    def _log_peer_refusal(self, conn: socket.socket, rejection: dict) -> None:
        """One bounded WARNING per refusal window per peer uid (#3845). Names the peer
        uid, the owner uid and the reason; never any request bytes. The window is lazy
        (no timer): the first refusal after a window expires carries "N suppressed in
        the previous window". A burst followed by silence therefore never prints its
        count."""
        peer_uid, own_uid = self._refused_peer_uids(conn)
        reason = rejection.get("reason")
        carried = self._peer_refusal_limiter.admit(
            peer_uid, time.monotonic(), PEER_REFUSAL_LOG_WINDOW, PEER_REFUSAL_LOG_MAX_UIDS)
        if carried is None:
            return
        tail = f"; {carried} suppressed in the previous window" if carried else ""
        try:
            logging.getLogger("engramd_owner").warning(
                "peer refused: uid %s (owner uid %s), reason %s; further refusals from uid %s "
                "suppressed for %ds%s",
                peer_uid, own_uid, reason, peer_uid, PEER_REFUSAL_LOG_WINDOW, tail)
        except Exception:
            pass  # a raising logging.Filter must never cost the peer its typed rejection or the drain

    def _emit_failure_record(self, key, level: int, msg: str, args_for, *,
                             exc_info: bool = False, limiter: "_KeyedRateLimiter | None" = None,
                             now: "float | None" = None) -> None:
        """The one body behind the failed-request logs (#4271): admit `key` through
        `self._request_failure_limiter` (REQUEST_FAILURE_LOG_WINDOW / _MAX_KEYS), append the
        suppressed-count tail to `msg` (a trailing "%s") and to the args, log at `level` on logger
        "engramd_owner", and swallow anything that goes wrong. `args_for(now)` builds the format
        args from the same monotonic `now` the limiter was given, inside the guard, so building them
        cannot raise either. Call it from the `except` block when `exc_info` is True. `limiter` (default the
        failure limiter) and `now` (default a fresh clock read) let the slow-request line use its own table
        and the clock read that decided it was slow. Never raises: a failing log layer must not cost the
        client its reply, the drain or the close."""
        try:
            if now is None:
                now = time.monotonic()
            carried = (self._request_failure_limiter if limiter is None else limiter).admit(
                key, now, REQUEST_FAILURE_LOG_WINDOW, REQUEST_FAILURE_LOG_MAX_KEYS)
            if carried is None:
                return
            tail = f"; {carried} suppressed in the previous window" if carried else ""
            logging.getLogger("engramd_owner").log(
                level, msg + "%s", *args_for(now), tail, exc_info=exc_info)
        except Exception:
            pass

    def _log_request_failure(self, route: str, cause: str, accept_time: float, deadline: float) -> None:
        """One bounded WARNING per (route, cause) per window for a request that did not end in a delivered,
        non-rejected reply (#4271). Names the route (the method only), the cause (a closed set) and the
        elapsed ms against the deadline ms; never params, SQL, args, row data, request_id or a response
        body. Never raises (see `_emit_failure_record`)."""
        self._emit_failure_record(
            (route, cause), logging.WARNING,
            "request failed: route %s, cause %s, elapsed %d ms of a %d ms deadline%s",
            lambda now: (route, cause, int(round((now - accept_time) * 1000)),
                         int(round((deadline - accept_time) * 1000)),
                         _split_text(self._current_marks(), now)))

    def _log_slow_request(self, route: str, accept_time: float, now: float) -> None:
        """One bounded WARNING per route per window for a DELIVERED request that took over
        SLOW_REQUEST_LOG_MS (#4271): `request slow: route R, elapsed E ms` + the split. Its own limiter, so
        it can never push a failure key out of the failure table. Route is the sanitized method only; never
        params, SQL, args, row data, request_id or a reply body. Never raises."""
        self._emit_failure_record(
            route, logging.WARNING, "request slow: route %s, elapsed %d ms%s",
            lambda now: (route, int(round((now - accept_time) * 1000)),
                         _split_text(self._current_marks(), now)),
            limiter=self._slow_request_limiter, now=now)

    def _begin_marks(self, accept_time: float) -> "_RequestMarks | None":
        """Start this request's phase marks on the calling thread. Never raises."""
        try:
            marks = _RequestMarks(accept_time)
            self._req_local.marks = marks
            return marks
        except Exception:
            return None

    def _current_marks(self) -> "_RequestMarks | None":
        """The calling thread's marks, or None outside a request. Never raises."""
        try:
            return self._req_local.marks
        except Exception:
            return None

    def _clear_marks(self) -> None:
        try:
            self._req_local.marks = None
        except Exception:
            pass

    def _log_handler_exception(self, route: str, exc_class: str, accept_time: float, deadline: float,
                               secondary: bool) -> None:
        """The outer guard's ONE ERROR (with traceback, so call it from the `except` block) for an
        exception that escaped the request handling (#4271 round 4). `secondary` False: the request's
        single record, `request failed: route, cause handler_error:<Class>, elapsed ...`, rate-limited per
        (route, "handler_error:<Class>"). `secondary` True: a record already exists, so this is a second,
        independent defect: `secondary exception after this request's failure record`, rate-limited per
        (route, "secondary:<Class>"). Same limiter and suppressed-count tail as the other request-failure
        logs. Never raises."""
        cause = "handler_error:" + exc_class
        if secondary:
            self._emit_failure_record(
                (route, "secondary:" + exc_class), logging.ERROR,
                "secondary exception after this request's failure record: route %s, cause %s",
                lambda now: (route, cause), exc_info=True)
        else:
            self._emit_failure_record(
                (route, cause), logging.ERROR,
                "request failed: route %s, cause %s, elapsed %d ms of a %d ms deadline%s",
                lambda now: (route, cause, int(round((now - accept_time) * 1000)),
                             int(round((deadline - accept_time) * 1000)),
                             _split_text(self._current_marks(), now)), exc_info=True)

    def _log_unexpected_exception(self, route: str) -> None:
        """The ONE ERROR (with traceback) for a request whose method raised unexpectedly (#4271 round 3):
        the sanitized route and the exception class, rate-limited per
        (route, "unexpected_exception:<Class>") by the same limiter as the failed-request WARNINGs, so a
        different bug on the same route inside the window is not suppressed by the first. The class is
        read from `sys.exc_info()` (call this from the `except` block): the same source `exc_info=True`
        reads for the traceback, so the named class and the traceback cannot disagree, and the signature
        and call site stay as they were. Never raises."""
        exc_type = sys.exc_info()[0]
        exc_class = exc_type.__name__ if exc_type is not None else "unknown"
        self._emit_failure_record(
            (route, "unexpected_exception:" + exc_class), logging.ERROR,
            "unexpected exception in method %s (%s)",
            lambda now: (route, exc_class), exc_info=True)

    def _take_refusal_drain_slot(self) -> bool:
        """Non-blocking: True if a drain slot was free (and is now taken)."""
        with self._refusal_drains_lock:
            if self._refusal_drains >= MAX_REFUSAL_DRAINS:
                return False
            self._refusal_drains += 1
            return True

    def _release_refusal_drain_slot(self) -> None:
        with self._refusal_drains_lock:
            self._refusal_drains -= 1

    def _drain_refused_request(self, conn: socket.socket, deadline: float) -> None:
        """After the typed rejection: shutdown(SHUT_WR), then read and DISCARD the
        refused peer's request until EOF, the drain budget, or max_request_bytes (#3845).
        Never parses what it reads."""
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            return
        budget = min(REFUSAL_DRAIN_BUDGET, deadline - time.monotonic())
        if budget <= 0:
            return
        end = time.monotonic() + budget
        consumed = 0
        while consumed < self.max_request_bytes:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            conn.settimeout(remaining)
            try:
                chunk = conn.recv(min(65536, self.max_request_bytes - consumed))
            except OSError:
                return  # includes socket.timeout
            if not chunk:
                return  # EOF
            consumed += len(chunk)

    def _check_peer_credentials_darwin(self, conn: socket.socket) -> dict | None:
        """Darwin arm of the peer check (#3666, design doc §2.2 + §2.5): same
        return contract as `_check_peer_credentials()` -- a §2.3 rejection wire
        dict for an unauthorised uid, None to proceed.

        `getsockopt(SOL_LOCAL=0, LOCAL_PEERCRED, 76)`, parsed with
        `struct.unpack_from("@IIh16I")` -- NEVER a slice, so a short buffer
        (measured: an 8-byte request returns 8 bytes with no error; the wrong
        LEVEL returns 4 zero bytes with no error) raises `struct.error`
        instead of decoding to uid 0. Then the buffer must be EXACTLY 76 bytes
        and `cr_version` must be 0, else `OwnerPeerCredentialsMalformed`
        (fail closed; `cr_version == 0` is §2.5's added requirement)."""
        if not hasattr(socket, "LOCAL_PEERCRED"):
            raise OwnerPermissionUnsupported(
                "refusing to check peer credentials: this platform has "
                "neither socket.SO_PEERCRED nor socket.LOCAL_PEERCRED"
            )
        raw = conn.getsockopt(SOL_LOCAL, socket.LOCAL_PEERCRED, DARWIN_PEERCRED_STRUCT_SIZE)
        cr_version, peer_uid, _ngroups, *_groups = struct.unpack_from(
            DARWIN_PEERCRED_STRUCT_FORMAT, raw
        )
        if len(raw) != DARWIN_PEERCRED_STRUCT_SIZE:
            raise OwnerPeerCredentialsMalformed(
                f"LOCAL_PEERCRED returned {len(raw)} bytes, expected exactly "
                f"{DARWIN_PEERCRED_STRUCT_SIZE}"
            )
        if cr_version != DARWIN_XUCRED_VERSION:
            raise OwnerPeerCredentialsMalformed(
                f"LOCAL_PEERCRED returned xucred cr_version {cr_version}, "
                f"this parser understands only {DARWIN_XUCRED_VERSION}"
            )
        own_uid = os.getuid()
        # uid mismatch, then §2.2's uid-0 clause (defence in depth: it changes
        # no outcome given the mismatch rule, see _check_peer_credentials()).
        if peer_uid != own_uid or (peer_uid == 0 and own_uid != 0):
            return {
                "status": "rejected",
                "reason": "peer_identity",
                "detail": f"connecting uid {peer_uid} is not this owner's uid {own_uid}",
                "remedy": "connect to the socket under your own $ENGRAM_HOME",
            }
        return None

    def _handle_connection(self, conn: socket.socket) -> None:
        # Contract item 8: end-to-end deadline measured from ACCEPT (i.e.
        # from entry to this handler). `accept_time` is the anchor and is
        # NEVER recomputed relative to "now" -- both the base `deadline`
        # below and any method-specific extension below are always
        # `accept_time + <some budget>`. _read_request_line() recomputes
        # the remaining budget and re-arms conn.settimeout() with it before
        # EVERY blocking recv -- see the module docstring's "Per-request
        # deadline" section. `deadline` itself may be widened once the
        # method is known (see below, round 2 / #3194) -- frame acquisition
        # happens BEFORE the method is parsed, so it is always bound by the
        # base `self.request_deadline`.
        accept_time = time.monotonic()
        deadline = accept_time + self.request_deadline
        # the method once it parsed as a str (#4271); read by fail() at call time. A request that parsed
        # with a non-str `method` keeps `<unparsed>` on purpose: there is no method name to report.
        route = "<unparsed>"
        # #4271: True once this request has a record (fail(), or the unexpected-exception .error()).
        # Every later exit, and the outer handler_error guard below, logs only while it is False.
        already_logged = False
        # #4271: the phase marks of this request, on this thread; cleared in the finally below.
        marks = self._begin_marks(accept_time)

        def fail(cause: str) -> None:
            # #4271: one WARNING per failed request. `_log_request_failure` never raises; the guard
            # also covers a replaced or broken method, so logging can never change the wire.
            nonlocal already_logged
            already_logged = True
            try:
                self._log_request_failure(route, cause, accept_time, deadline)
            except Exception:
                pass

        try:
            rejection = self._check_peer_credentials(conn)
            if rejection is not None:
                self._log_peer_refusal(conn, rejection)
                # Bounded by the SAME remaining deadline as every other
                # send in this method (reviewer-fairy catch on #3201: this
                # send previously had no timeout at all, unlike the
                # request's own later, deadline-bound sendall() below --
                # a peer that stops reading after triggering a peer-
                # identity rejection could otherwise hold this thread
                # indefinitely).
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    conn.settimeout(remaining)
                    try:
                        conn.sendall((json.dumps(rejection) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                    else:
                        if self._take_refusal_drain_slot():
                            try:
                                self._drain_refused_request(conn, deadline)
                            finally:
                                self._release_refusal_drain_slot()
                return
            framing: dict = {}
            line = self._read_request_line(conn, deadline, framing)
            if line is None:
                # deadline exceeded, oversized, malformed framing, or peer closed -- drop (nothing sent).
                # A peer that closed having sent ZERO bytes (a connect-and-close) is not a failed request.
                if not framing.get("closed_empty"):
                    fail("request_unread")
                return
            try:
                request = json.loads(line.decode("utf-8").strip())
            except (json.JSONDecodeError, UnicodeDecodeError):
                fail("malformed_request")
                return  # malformed request -- drop; a U1 client sees Unavailable, not a hang
            if not isinstance(request, dict):
                fail("malformed_request")
                return
            # Round 2 (#3194): the deadline is method-aware, chosen once
            # the method is parsed, but still anchored to accept_time --
            # "the deadline is still measured from accept and never
            # resets" (Borges's ruling). snapshot() gets its own, larger,
            # named budget because 5s is not a realistic backup budget for
            # a real knowledge.db; "no budget for internal operations" is
            # not an allowed value. See the module docstring's
            # "Per-request deadline, round 2" section for the full
            # mechanism and its justification.
            method = request.get("method")
            if isinstance(method, str):
                route = _request_failure_text(method)
            if method == "snapshot":
                deadline = accept_time + self.snapshot_request_deadline
            if marks is not None:
                marks.dispatch_begin()
            try:
                response = self._dispatch(request, deadline)
            except Exception as exc:
                if marks is not None:
                    marks.dispatch_done()
                # Catch-all for an UNEXPECTED exception in any method (the
                # deadline/limit aborts and every other deliberate refusal are
                # mapped INSIDE the handlers and returned, so they never reach
                # here). Without it the thread died silently, the client saw a
                # closed socket, read it as Unavailable and told the agent to
                # restart a healthy owner. `Exception`, not BaseException:
                # SystemExit / KeyboardInterrupt still propagate.
                # #4271: the sanitized route and the shared limiter, never the raw client-supplied method.
                already_logged = True
                self._log_unexpected_exception(route)
                response = {
                    "status": "rejected",
                    "reason": "internal_error",
                    "detail": f"{type(exc).__name__}: {exc}"[:200],
                    "remedy": "owner bug (an unexpected exception inside the owner, not an outage): see the owner log",
                }
            else:
                if marks is not None:
                    marks.dispatch_done()
            # Bound the response send by the SAME (possibly method-
            # extended) remaining deadline -- a client that stops reading
            # after sending its request shouldn't be able to hold this
            # thread past the request's own budget either. Not explicitly
            # one of the 10 numbered contract items (which name the READ
            # side), but a direct extension of the same "one deadline per
            # request, end to end, on both sides of the socket" principle
            # (docs/internal/2652-engrammanager-design.md SS5.1) -- flagged in the
            # fairy handoff. This is ALSO the mechanism by which a
            # deadline-aborted snapshot's own {"status": "rejected", ...}
            # wire dict USED to never reach the wire (round 5: it was
            # composed at the request deadline by construction). Round 6
            # splits the budget instead -- _handle_snapshot() stops
            # execution SNAPSHOT_RESPONSE_RESERVE early, so its response is
            # composed with time still in hand and passes this gate. THIS
            # GATE IS DELIBERATELY UNCHANGED: it still drops a response
            # composed after the request deadline (a scheduler stall past
            # the reserve), which a snapshot() client reads as Unavailable
            # == indeterminate.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not already_logged:
                    fail("deadline_before_send")
                return
            conn.settimeout(remaining)
            # A `read` reply arrives pre-rendered from its size-checked fragments
            # (#3678 cut 2); everything else is serialized here as before.
            text = getattr(response, "wire_text", None)
            if text is None:
                text = json.dumps(response)
            try:
                conn.sendall((text + "\n").encode("utf-8"))
            except OSError as exc:
                # A client that already timed out produces this; the owner's log was silent.
                if not already_logged:
                    fail(f"send_failed:{type(exc).__name__}")
            else:
                # Delivered. Only a `rejected` reply is a failed request (never the body, only its reason).
                if not already_logged:
                    try:
                        rejected = response.get("status") == "rejected"
                        reason = response.get("reason") if rejected else None
                    except Exception:
                        rejected, reason = False, None
                    if rejected:
                        fail("rejected:" + _request_failure_text(reason))
                    elif method != "snapshot":
                        # #4271: a delivered request over SLOW_REQUEST_LOG_MS gets one bounded line. Under
                        # the threshold this is one clock read and one compare: no string, no log call.
                        try:
                            slow_now = time.monotonic()
                            if int(round((slow_now - accept_time) * 1000)) > SLOW_REQUEST_LOG_MS:
                                self._log_slow_request(route, accept_time, slow_now)
                        except Exception:
                            pass
        except Exception as exc:
            # #4271: an exception raised outside _dispatch (json.loads RecursionError on deeply nested
            # input, json.dumps on an unserializable response, conn.settimeout, _read_request_line, ...)
            # is an owner bug and leaves exactly ONE ERROR record (with its traceback): cause
            # `handler_error:<ClassName>`. This guard is the single record, so it RETURNS rather than
            # re-raising (re-raising would add _worker's own ERROR: two records for one request).
            # When this request already has a record, the escape is a second, independent defect: it
            # gets one labelled "secondary exception" ERROR instead of vanishing. The wire, the drain
            # and the close (the finally below) are untouched; _worker stays the last resort for what
            # this guard cannot see (e.g. an exception raised by the close).
            self._log_handler_exception(route, type(exc).__name__, accept_time, deadline, already_logged)
            return
        finally:
            try:
                conn.close()
            finally:
                self._clear_marks()

    def _read_request_line(self, conn: socket.socket, deadline: float,
                           framing: dict | None = None) -> bytes | None:
        """Accumulate bytes until a '\\n'-terminated line completes, the
        deadline passes, the request exceeds max_request_bytes, or the
        peer closes. Returns None for every non-success case (the caller
        drops the connection without responding); returns the raw line
        bytes (including the trailing newline) on success.

        `framing` (#4271), when given, gets `closed_empty = True` iff the peer closed
        (EOF or a connection error) having sent ZERO bytes: a connect-and-close, which
        the caller does not count as a failed request."""
        data = b""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            conn.settimeout(remaining)
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                return None
            except OSError:
                if framing is not None and not data:
                    framing["closed_empty"] = True
                return None
            if not chunk:
                if framing is not None and not data:
                    framing["closed_empty"] = True
                return None  # peer closed
            data += chunk
            if len(data) > self.max_request_bytes:
                # Contract item 10 -- a runaway peer cannot grow the
                # buffer without limit. Drop rather than respond: this
                # mirrors engramd_client's own symmetric behavior on the
                # opposite side (MAX_RESPONSE_BYTES), which also just
                # gives up rather than trying to compose a reply around an
                # already-oversized, still-incomplete message.
                return None
            if b"\n" in data:
                return data

    # -- dispatch ------------------------------------------------------

    def _dispatch(self, request: dict, deadline: float) -> dict:
        """Contract items 3, 4, 5, 7: version check on every request (not
        a separate handshake step, per U1's own design), then `ping` /
        `snapshot` / unknown-operation.

        `deadline` (round 2, #3194) is the SAME (possibly method-extended)
        deadline `_handle_connection()` computed -- threaded through here
        so `_handle_snapshot()` can bound its own execution by it, not just
        the framing around it. `ping` ignores it; it does no bounded work."""
        sent_version = request.get("contract_version")
        rejection = ec.check_contract_version(sent_version, owner=self.contract_version)
        if rejection is not None:
            return _rejected_wire(rejection)

        method = request.get("method")
        params = request.get("params")
        if not isinstance(params, dict):
            params = {}

        handler = self._methods.get(method) if isinstance(method, str) else None
        if handler is not None:
            kind_refusal = _method_kind_refusal(method, self._method_kinds.get(method))
            if kind_refusal is not None:
                return kind_refusal
            if method not in NO_STORE_METHODS:
                # #3240 item 2: the owner's own displacement self-check,
                # for EVERY known store-touching method (guarded by
                # default; unknown methods never reach here, so they cost
                # no /proc scan). detection_unavailable is NOT
                # displacement -- assert_not_displaced returns quietly.
                try:
                    engram_walguard.assert_not_displaced(str(self.store_path))
                except engram_walguard.SubstrateDisplaced as exc:
                    self._displaced = True
                    return _displaced_rejection(exc)
            if method in WIRE_REQUEST_ID_METHODS:
                # #3879: a write whose params cannot carry a request_id gets the envelope's (the idempotency key).
                return handler(params, deadline, request.get("request_id"))
            return handler(params, deadline)

        return {
            "status": "rejected",
            "reason": "unknown_operation",
            "detail": f"no such operation: {method!r}",
            "remedy": (
                "check the method name against the owner's supported "
                f"operations (this build: {', '.join(self._methods)})"
            ),
        }

    def _handle_ping(self, params: dict, deadline: float) -> dict:
        return {
            "status": "ok",
            "result": {
                "contract_version": self.contract_version,
                "store_path": str(self.store_path),
                **self._build_identity,  # #5318: at most build_stamp and build_commit
                **self._slow_light_report(),  # #5297: only once a light body was slow
            },
        }

    # -- the write ledger (#5298) ------------------------------------------------

    _ledger_now = staticmethod(time.time)

    def _ledger_lookup(self, entry, reused) -> "dict | None":
        """The replay check, run under `_owner_lock` before anything is executed: None = no row, run the op; else the
        answer (a replay, `reused()`, or a typed refusal). Reads only."""
        conn = self._owner_conn
        if conn.in_transaction:  # never replay an uncommitted row; `_owner_write` refuses the leaked transaction
            return None
        try:
            row = conn.execute(lg.LOOKUP_SQL, entry.key).fetchone()
        except sqlite3.Error as exc:
            refusal = _write_sqlite_error(
                exc, entry.method, _LEDGER_BUSY_REMEDY,
                "retry with the SAME request_id; if it persists check the store's disk and permissions")
            if refusal.get("_busy"):
                refusal["detail"] = ("the store stayed locked by another writer for the whole lock-wait budget, so the "
                                     "write ledger could not be read; this request wrote nothing")
            return refusal
        return None if row is None else self._ledger_replay(entry, row, reused)

    def _ledger_replay(self, entry, row, reused) -> dict:
        """The answer a stored row gives to the same (method, request_id)."""
        digest, text, verdict = row[0], row[1], row[2]
        if digest != entry.digest:
            return reused()
        unverified = verdict != LEDGER_DURABLE
        if verdict == lg.PENDING:
            verdict = "indeterminate"
        if row[2] == lg.PENDING:
            logging.getLogger("engramd_owner").warning("%s: replay of a committed write: %s", entry.method,
                                                       _NO_VERDICT_RECORDED)
        if text is None:
            return {**_df_rejection(
                "replayed_unreproducible",
                "this request_id already committed, and its reply was too large to store",
                "do not retry with a new request_id (it would write again); read the current state instead"),
                "params_digest": digest, "commit": "committed_unverified" if unverified else "committed",
                "verdict": verdict}
        # A create's caller has no other way to the id it was given, so a row with no verdict still answers its
        # stored reply, marked unverified: only the server reads it, and it renders the failure shape.
        pending_create = row[2] == lg.PENDING and entry.method in lg.CREATE_WRITE_OPS
        if row[2] == lg.PENDING and not pending_create:
            return {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: {_NO_VERDICT_RECORDED}",
                "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and "
                "inspect what it wrote"),
                "commit": "committed_unverified", "verdict": verdict}
        reply = json.loads(text)
        if reply.get("status") == "ok":
            reply["result"]["duplicate"] = True
        reply["verdict"] = verdict
        if pending_create:
            reply["commit"] = "committed_unverified"
        return reply

    def _ledger_insert(self, conn: sqlite3.Connection, entry, response: "dict | None") -> None:
        """The row, inside the op's own open transaction, with the verdict still `pending`."""
        conn.execute(lg.INSERT_SQL, (*entry.key, entry.digest, lg.encode_reply(entry.method, response), lg.PENDING,
                                     self._ledger_now()))

    def _ledger_fresh_connection(self) -> sqlite3.Connection:
        """A connection that has never seen the write (opened per call, never pooled)."""
        return _connect_store_ro(self.store_path, busy_seconds=LEDGER_READBACK_BUSY_SECONDS)

    def _ledger_verdict(self, conn: sqlite3.Connection, entry, same_ok: bool, fresh_ok) -> str:
        """The read-back verdict of a committed write. `same_ok` is the op's check on the writing connection;
        `fresh_ok(connection)` is the same check on a fresh one. Each side also needs the ledger row to be there.
        durable = both confirm; not_durable = both deny; anything else (a failed read included) indeterminate."""
        try:
            same = same_ok and conn.execute(lg.PRESENT_SQL, entry.key).fetchone() is not None
            fresh_conn = self._ledger_fresh_connection()
            try:
                fresh = (bool(fresh_ok(fresh_conn))
                         and fresh_conn.execute(lg.PRESENT_SQL, entry.key).fetchone() is not None)
            finally:
                fresh_conn.close()
        except Exception as exc:
            logging.getLogger("engramd_owner").warning("%s read-back could not be done (%s)", entry.method,
                                                       type(exc).__name__)
            return "indeterminate"
        if same and fresh:
            return LEDGER_DURABLE
        if not same and not fresh:
            return "not_durable"
        return "indeterminate"

    def _ledger_settle(self, conn, guard, entry, response: dict, verdict: str) -> None:
        """Write the read-back verdict (and the reply it gave) to the committed row, in its own commit. On any
        failure the row stays `pending`, which replays as unverified."""
        give_up_at = time.monotonic() + lg.LEDGER_SETTLE_WAIT_SECONDS
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(lg.SETTLE_SQL, (lg.encode_reply(entry.method, response), verdict, *entry.key))
                guard.allow_commit = True
                conn.commit()
                guard.allow_commit = False
                return
            except Exception as exc:
                guard.allow_commit = False
                if conn.in_transaction:
                    _write_abort(conn, guard, entry.method)
                text = str(exc).lower()
                if ("locked" in text or "busy" in text) and time.monotonic() < give_up_at:
                    time.sleep(USE_REWARD_BUSY_RETRY_SLEEP)
                    continue
                logging.getLogger("engramd_owner").error(
                    "%s: the read-back verdict was not recorded (%s); a replay will answer unverified",
                    entry.method, type(exc).__name__)
                return

    def _ledger_prune_locked(self) -> str:
        """The age prune (engramd_ledger.prune). The caller holds `_owner_lock` and no transaction is open. A
        failure is logged and never reaches the op that triggered it. Disk growth is logged, never evicted."""
        log = logging.getLogger("engramd_owner")
        self._ledger_prune_due = time.monotonic() + lg.LEDGER_PRUNE_INTERVAL_SECONDS
        conn = self._owner_conn
        if conn is None or self._displaced or conn.in_transaction:
            return "skipped"
        try:
            busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            conn.execute("PRAGMA busy_timeout = 0")
            try:
                outcome, count, size = lg.prune(conn, self._ledger_now())
            finally:
                if conn.in_transaction:
                    conn.rollback()
                conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
        except Exception as exc:
            log.warning("write ledger: prune did not run (%s)", type(exc).__name__)
            return "failed"
        if outcome == "refused":
            log.warning("write ledger: prune refused, more than the retention window has passed since the last run "
                        "(a clock jump or an idle gap); %d rows are kept for one more window", count)
        level = logging.WARNING if count > lg.LEDGER_ROWS_WARN else logging.DEBUG
        log.log(level, "write ledger: %d rows, %d reply bytes", count, size)
        return outcome

    # -- the owner's first write (#3822) ---------------------------------------

    def _use_reward_memory_config(self) -> dict:
        """The `memory` block of THIS owner's own `ENGRAM_HOME/config.json`, read FRESH on every call (never cached
        at start: `current_turn` moves at sleep). PARITY with the direct path (the hook reads the same file through
        the same function): an absent file or one without a `memory` block yields the defaults (turn 0, not an
        error); a torn / unparseable file, a FIFO or a directory raises, which the shared `use_reward` reports as
        `restamp_error` with the bump standing."""
        return er.read_memory_config(self.engram_home / "config.json")

    def _use_reward_read_utility(self, conn: sqlite3.Connection, ids) -> dict:
        """{id: utility_score or 0.0} for each of `ids` that has a row (NULL counts as 0.0, as the Q-update does)."""
        out: dict = {}
        for nid in ids:
            r = conn.execute("SELECT utility_score FROM nodes WHERE id = ?", (nid,)).fetchone()
            if r is not None:
                out[nid] = r[0] if r[0] is not None else 0.0
        return out

    def _use_reward_read_rows(self, conn: sqlite3.Connection, ids) -> dict:
        """{id: {utility_score, importance_score, recall_turn}} for each of `ids` that has a row, in the order
        given. Used twice per op: inside the transaction (the EXPECTED values) and again after COMMIT (the ACTUAL
        values, SS5.4 read-back). Both reads run on the owner connection under the op's allowlist."""
        rows: dict = {}
        for nid in ids:
            r = conn.execute(
                "SELECT utility_score, importance_score, recall_turn FROM nodes WHERE id = ?", (nid,)
            ).fetchone()
            if r is not None:
                rows[nid] = {"utility_score": r[0], "importance_score": r[1], "recall_turn": r[2]}
        return rows

    def _handle_use_reward(self, params: dict, deadline: float) -> dict:
        """The typed `use_reward` write (kind `write`). Wire: params exactly {node_ids, action, request_id}.

        Order: (1) validate, touching no connection (`_use_reward_param_refusal`); (2) take `_owner_lock`, waiting
        at most OWNER_WRITE_LOCK_WAIT (`busy` otherwise); the SQLite busy wait is the REMAINING part of that one budget; (3) UNDER THAT LOCK, dedupe check,
        execution and recording, so two concurrent calls with one request_id cannot both bump; (4) install the
        op-scoped restrictive authorizer on `_owner_conn` BEFORE the transaction opens and restore the permissive
        placeholder in a `finally` on every exit path; (5) run the SHARED `engram_restamp.use_reward` (bump THEN
        restamp, the restamp in its own SAVEPOINT) in ONE transaction; read the touched columns (EXPECTED); COMMIT;
        re-read them from the committed store (ACTUAL); `ok` only if every compare matches exactly.

        Outcomes: `ok` (ack fields: updated, bumped, restamped, restamp_error, rows, duplicate); `write_denied`
        (the authorizer denied a statement: the whole op is rolled back, no partial bump -- including a denial the
        shared function's restamp guard would otherwise absorb as `restamp_error`); `busy` (the one wait budget ran out: nothing committed, rolled back, determinate) /
        `use_reward_write_failed` (any other sqlite3.Error, rolled back); `readback_mismatch` (COMMITTED but unverified:
        the commit cannot be undone at that point, so it is reported loudly, naming the id(s), and recorded so a
        replay re-reports instead of re-bumping). A bump committed with a failed restamp is an `ok` ack with
        `restamp_error` set, never a silent success. The committed outcome is recorded in the write ledger
        (engramd_ledger), in the op's own transaction, so a replay survives an owner restart; a rejection before the
        commit records nothing, so a retry of the same request_id runs."""
        refusal = _use_reward_param_refusal(params)
        if refusal is not None:
            return refusal
        node_ids: list = list(params["node_ids"])
        action: str = params["action"]
        request_id: str = params["request_id"]
        entry = lg.Entry("use_reward", request_id, lg.params_digest({"node_ids": node_ids, "action": action}))

        def reused() -> dict:
            return _df_rejection(
                "use_reward_request_id_reused", "this request_id was already used for a different payload",
                "generate a fresh request_id per distinct operation; reuse one only to retry the SAME call")

        return self._owner_write(
            "use_reward", deadline, lambda: _UseRewardGuard(records=True),
            lambda conn, guard: self._use_reward_execute(conn, guard, node_ids, action, entry),
            intercept=lambda: self._ledger_lookup(entry, reused))

    def _owner_write(self, op: str, deadline: float, make_guard, attempt, *, intercept=None,
                     busy_remedy: "str | None" = None) -> dict:
        """The shared scaffold of every owner write (`WRITE_METHODS`); `_handle_use_reward` and
        `_handle_advance_moment_cursor` both run through it (one definition of the wait budget, the lock, the
        displacement re-check, the open-transaction refusal, the busy-timeout switch and the authorizer install /
        restore). `op` names the op in the typed refusals (`<op>_owner_stopping`, `<op>_txn_open`).

        Order: take `_owner_lock`, waiting at most OWNER_WRITE_LOCK_WAIT (`busy` otherwise; the SQLite busy wait is
        the REMAINING part of that one budget); UNDER THAT LOCK, the optional `intercept()` (a recording op's ledger
        lookup: a non-None answer is returned as is), the in-lock displacement re-check, the open-transaction
        refusal; then install the op-scoped restrictive authorizer (`make_guard()`) BEFORE the transaction opens
        and `attempt(conn, guard)` it, retrying a `_busy` attempt every USE_REWARD_BUSY_RETRY_SLEEP until the
        budget is spent; authorizer and busy_timeout are restored in a `finally` on every exit path. A recording op
        (one with an `intercept`) then runs the ledger's age prune when it is due, outside any transaction."""
        marks = self._current_marks()
        wait_started = time.monotonic()
        budget = max(0.0, min(OWNER_WRITE_LOCK_WAIT, deadline - wait_started))
        got_lock = self._owner_lock.acquire(timeout=budget)
        if marks is not None:  # #4271: the acquired time, taken once, on both outcomes
            marks.lock_section_now(got_lock, wait_started)
        if not got_lock:
            return _use_reward_busy("the owner's write lock was not free within the lock-wait budget",
                                    busy_remedy if intercept is None else _LEDGER_BUSY_REMEDY)
        try:
            conn = self._owner_conn
            if conn is None or self._displaced:
                return _df_rejection(f"{op}_owner_stopping", "the owner is stopping or its store handle is gone",
                                     "retry once the owner is running again")
            # (a leaked transaction: the lookup reads nothing, and nothing at all is executed here)
            if intercept is not None and not conn.in_transaction:
                # SQLite's own busy wait is off for the lookup too: the loop below waits against the one budget
                lookup_busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                try:
                    conn.execute("PRAGMA busy_timeout = 0")
                    answered = intercept()
                    while answered is not None and answered.pop("_busy", False):
                        if time.monotonic() >= wait_started + budget:
                            break
                        time.sleep(USE_REWARD_BUSY_RETRY_SLEEP)
                        answered = intercept()
                finally:
                    conn.execute(f"PRAGMA busy_timeout = {int(lookup_busy_ms)}")
                if answered is not None:
                    return answered

            # The dispatch-time displacement check can be stale by the whole lock wait: re-check here, under the lock,
            # before anything is executed, and handle it exactly as `_dispatch` does.
            try:
                engram_walguard.assert_not_displaced(str(self.store_path))
            except engram_walguard.SubstrateDisplaced as exc:
                self._displaced = True
                return _displaced_rejection(exc)
            # Never start on top of someone else's open transaction on the shared connection (every user holds
            # `_owner_lock`, so this means a leaked transaction): nothing is executed, and it is left alone.
            if conn.in_transaction:
                return _df_rejection(
                    f"{op}_txn_open", "the owner's store connection already has a transaction open",
                    "owner defect: a previous user of the connection left a transaction open; see the owner log")
            # SQLite's OWN busy wait is switched OFF for the op (busy_timeout = 0) and the wait is done here, as a
            # retry loop against the one budget. MEASURED (macOS, SQLite 3.53.4, Python 3.12): SQLite's busy
            # handler overshoots its timeout badly (busy_timeout = 1000 ms waited 2.4-2.6 s; 300 ms waited ~1.2 s;
            # the same for connect(timeout=)), so it cannot enforce a TOTAL bound that a client deadline sits on.
            # `PRAGMA busy_timeout` is the only way to change it after connect (python's sqlite3 has no setter) and
            # the op authorizer denies PRAGMA, so it runs HERE, while the permissive authorizer is still installed;
            # the previous value is restored in the same `finally` as the authorizer, after the permissive one is
            # back. A busy attempt rolled back completely, so retrying the whole transaction is safe.
            give_up_at = wait_started + budget
            prev_busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]

            # ONE try/finally opens here, before the first thing that changes the connection, and restores BOTH
            # changes on every exit (authorizer first, then the PRAGMA), each in its own inner try so one failing
            # cannot skip the other.
            guard = None
            try:
                conn.execute("PRAGMA busy_timeout = 0")
                guard = make_guard()
                conn.set_authorizer(guard.authorizer)
                while True:
                    guard.reset()
                    response = attempt(conn, guard)
                    if not response.get("_busy"):
                        break
                    left = give_up_at - time.monotonic()
                    if left <= 0:
                        break
                    time.sleep(min(USE_REWARD_BUSY_RETRY_SLEEP, left))
                response.pop("_busy", None)
            finally:
                try:
                    if conn.in_transaction:  # belt and braces: on ANY exit the connection is left transaction-free
                        if guard is not None:
                            guard.allow_rollback = True
                        conn.rollback()
                except Exception:
                    logging.getLogger("engramd_owner").error("%s final rollback failed", op, exc_info=True)
                try:
                    conn.set_authorizer(_owner_internal_authorizer)
                except Exception:
                    logging.getLogger("engramd_owner").error("%s authorizer restore failed", op, exc_info=True)
                try:
                    if guard is not None:
                        guard.allow_busy_pragma = True  # only matters if the permissive restore above failed
                    conn.execute(f"PRAGMA busy_timeout = {int(prev_busy_ms)}")
                except Exception:
                    logging.getLogger("engramd_owner").error("%s busy_timeout restore failed", op, exc_info=True)
            if intercept is not None and time.monotonic() >= self._ledger_prune_due:
                self._ledger_prune_locked()
            return response
        finally:
            if marks is not None:
                marks.lock_released()
            self._owner_lock.release()

    # -- the in-place-update and edge tools (#5437) ------------------------------

    def _handle_tool_write(self, tool: str, params: dict, deadline: float) -> dict:
        """One of `lg.TOOL_WRITE_OPS` or `lg.FOCUS_WRITE_OPS` (kind `write`): run the tool's own body in ONE transaction, record it in the
        write ledger, commit; then, outside the write lock's transaction, run what the body deferred and build the
        reply. Wire: params exactly {payload_json, request_id}, and for a tool with a vector block
        (`lg.VECTOR_WRITE_OPS`) also `embedding`, the vector block the server computed, and for a tool of
        `lg.FACT_WRITE_OPS` also `server_facts`, checked for type, length and vocabulary, NOT truth (nothing
        security-relevant may gate on it). The ack's `result.reply` is the tool's reply
        string; `result.banner` says whether the server attaches its degraded-store banner to it.

        Only a call that changed at least one row is committed and recorded: a refusal or an "already there"
        answer is rolled back, leaves no row, and is answered with the body's own reply."""
        has_vector = tool in lg.VECTOR_WRITE_OPS
        has_blocks = tool in lg.BLOCKS_WRITE_OPS
        has_facts, facts = tool in lg.FACT_WRITE_OPS, None
        if isinstance(params, dict) and ("server_facts" in params) != has_facts:
            return _server_facts_refusal(tool, f"{tool} {'needs' if has_facts else 'takes no'} server_facts")
        if has_facts and isinstance(params, dict):
            params = dict(params)
            facts = params.pop("server_facts")
        refusal = (_blocks_write_param_refusal if has_blocks else
                   _create_write_param_refusal if has_vector else _tool_write_param_refusal)(tool, params)
        if refusal is not None:
            return refusal
        text, request_id = params["payload_json"], params["request_id"]
        # The numbers of a vector are left out of the digest: they follow from the payload, and a retry that embeds
        # again may differ in a bit.
        block = params["embedding"] if has_vector and not has_blocks else None
        blocks = params["blocks"] if has_blocks else None
        if blocks is not None:
            try:
                tw_core = _engram_tool_writes(self.engram_home).core
                tw_core.check_prepared_blocks(blocks)
            except Exception as exc:  # noqa: BLE001 -- a named refusal, or the import failure answered below
                if getattr(exc, "reason", None) is not None:
                    return _df_rejection(exc.reason, exc.detail, exc.remedy)
            if any(b is not None and not _create_block_ok(b) for b in blocks.values()):
                return _df_rejection(
                    "invalid_blocks", "a vector block of the call is not one the owner can use; nothing was "
                    "written", "put the MCP server and the owner on the same build and repeat the call")
        try:
            tw = _engram_tool_writes(self.engram_home)
        except Exception as exc:  # noqa: BLE001 -- named, never a half-run
            logging.getLogger("engramd_owner").warning("%s: engram_tool_writes could not be imported: %s", tool, exc)
            return _df_rejection(
                "tool_write_runtime_unavailable", "the owner could not import the tool's body",
                "the owner's runtime is incomplete (engram_tool_writes.py and the family modules must sit beside "
                "engramd_owner.py); reinstall the plugin and restart the owner")
        if has_facts and not tw.server_facts_ok(facts):
            return _server_facts_refusal(tool, f"the server_facts block of {tool} is not the closed block of it")
        # The facts are stored with the node, so they are part of what a request id stands for.
        entry = lg.Entry(tool, request_id, lg.params_digest(
            {"payload_json": text, **({"server_facts": facts} if has_facts else {}),
             **({"blocks": _blocks_digest_form(blocks)} if has_blocks else {})}))

        def reused() -> dict:
            return _df_rejection(
                "request_id_reused", "this request_id was already used for a different payload",
                "generate a fresh request_id per distinct operation; reuse one only to retry the SAME call")

        def replay_check():
            answered = self._ledger_lookup(entry, reused)
            if answered is None and has_vector:
                self._fill_vec_ready(self._owner_conn)  # vec0 for the mirror, before the authorizer goes on
            return answered

        answer = self._owner_write(
            tool, deadline,
            lambda: _UseRewardGuard(allows=_tool_write_allows(tool), records=True),
            lambda conn, guard: self._tool_write_execute(conn, guard, tw, entry, text, block, facts, blocks),
            intercept=replay_check,
            busy_remedy="retry with the SAME request_id (nothing was written, so the retry runs fresh)")
        return self._tool_write_finish(tw, entry, text, answer, deadline, blocks if has_blocks else block, facts)

    def _tool_write_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", tw, entry, text: str,
                            block: "dict | None" = None, facts: "dict | None" = None,
                            blocks: "dict | None" = None) -> dict:
        """The transaction of one tool write; runs with the tool's allowlist installed and `_owner_lock` held.
        `block`: the vector block of a tool in `lg.VECTOR_WRITE_OPS`. `facts`: that of `lg.FACT_WRITE_OPS`.
        `blocks`: a SET of vector blocks keyed by role, for a tool in `lg.BLOCKS_WRITE_OPS` (#5473)."""
        tool = entry.method
        core = tw.core
        finished = []
        vectors = [] if block is None or "vector" not in block else [block["vector"]]
        if blocks is not None:
            try:
                core.check_prepared_blocks(blocks)
            except core.PreparedVectorRefused as exc:
                return _df_rejection(exc.reason, exc.detail, exc.remedy)
            for role in core.PREPARED_ROLES:  # a fixed order: the same call gets the same refusal
                if blocks.get(role) is not None:
                    if not _create_block_ok(blocks[role]):
                        return _df_rejection(
                            "invalid_blocks", "a vector block of the call is not one the owner can use; nothing "
                            "was written", "put the MCP server and the owner on the same build and repeat the call")
                    if "vector" in blocks[role]:
                        vectors.append(blocks[role]["vector"])
        for vector in vectors:
            reason = core.prepared_vector_refusal(vector)
            if reason is not None:
                return _df_rejection(
                    reason, "the vector sent with the call is not one the store can hold; nothing was written",
                    "check the embedding model in $ENGRAM_HOME/config.json, then repeat the call")

        def finish(reply: str) -> str:
            finished.append(True)
            return reply

        def failed(exc: BaseException) -> dict:
            _write_abort(conn, guard, tool)
            if guard.denials:
                return _write_denied(guard, "tool body")
            if isinstance(exc, core.PreparedVectorRefused):  # a named refusal of the whole write
                return _df_rejection(exc.reason, exc.detail, exc.remedy)
            remedy = "retry with the SAME request_id; if it persists see the owner log"
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, tool, "retry with the SAME request_id (nothing was written, so the retry runs fresh)", remedy)
            return _df_rejection(f"{tool}_write_failed",
                                 f"the write failed ({type(exc).__name__}); the op was rolled back", remedy)

        shadow_guard_before = None
        if tool in lg.VECTOR_WRITE_OPS:
            shadow_guard_before = _set_shadow_table_guard(conn, True)
            if shadow_guard_before is None:
                summaries = tool == lg.SUMMARIES_WRITE_OP
                flag = (tw.SUMMARIES_FLAG_KEY if summaries else
                        tw.OBSERVATION_FLAG_KEY if tool in lg.BLOCKS_WRITE_OPS else "creates_via_owner")
                return _df_rejection(
                    "create_guard_unavailable",
                    f"this Python cannot protect the index tables while a {'vector write' if summaries else 'create'} "
                    "runs; nothing was written",
                    f"run the owner with Python 3.12 or newer, or turn engramd.{flag} off")
        try:
            try:
                # As `_get_db` sets it on the direct path. A PRAGMA has no effect inside a transaction, so it runs
                # first; the guard admits this one statement only while the flag is open.
                self._tool_write_foreign_keys(conn, guard, True)
                if tool in lg.VECTOR_WRITE_OPS:
                    self._tool_write_mark_shadow_tables(conn, guard)
                conn.execute("BEGIN IMMEDIATE")
                before = conn.total_changes
                # the bodies read columns by name, as on the direct path
                savepoints = (SUMMARIES_SAVEPOINT,) if tool == lg.SUMMARIES_WRITE_OP else (USE_REWARD_SAVEPOINT,)
                lent = core.LentConnection.for_write(conn, savepoints=savepoints, row_factory=sqlite3.Row)
                with (core.lend_connection(lambda: lent), core.owner_write() as post, core.prepared_embedding(block),
                      core.prepared_embeddings(blocks)):
                    raw = tw.run_body(tool, text, finish,
                                      **({"server_facts": facts} if facts is not None else {}))
                if guard.denials:
                    _write_abort(conn, guard, tool)
                    return _write_denied(guard, "tool body")
                reply = json.loads(raw)
                # Measured, never read off the status word. A body that asked for a rollback, or that changed rows
                # and never asked for a commit, keeps nothing on the direct path either.
                wrote = (conn.total_changes != before and lent.commit_count > 0 and not lent.rollback_attempts)
                if not wrote:
                    _write_abort(conn, guard, tool)
                    if lent.rollback_attempts and isinstance(reply, dict) and "error" in reply:
                        # The body caught a failure and asked for a rollback: a failed write, not an answer. Its
                        # own error text travels as the detail, and the server gives it to the agent unchanged.
                        return _df_rejection(TOOL_BODY_ROLLED_BACK, raw, "read the current state back before repeating")
                    refused = {"raw": raw, "finished": bool(finished)}
                    if tool in tw.CREATE_WRITES and isinstance(reply, dict) and tw.REFUSAL_TARGETS_KEY in reply:
                        # A blocked derive: the targets travel beside the refusal, never inside the agent's reply.
                        refused["unblock_targets"] = reply.pop(tw.REFUSAL_TARGETS_KEY)
                        refused["raw"] = json.dumps(reply)
                    return {"status": "ok", "result": refused}
                focus = tool in tw.FOCUS_WRITES
                response = {"status": "ok", "result": {
                    "tool": tool, "reply": reply, "post": post,
                    # what the stored form needs and only the transaction can give
                    "trace_index": (tw.id_codes(tool, json.loads(text), reply) if focus or tool in tw.CODED_CREATES
                                    else tw.trace_indexes(lent, reply))}}
                ids = tw.mentioned_ids(json.loads(text), reply)
                if tool in tw.CREATE_WRITES:
                    new_ids = tw.created_ids(conn, tool, reply)
                    tw.check_reply(tool, json.loads(text), reply)

                    def snapshot(connection, ids):
                        return tw.create_snapshot(connection, ids, new_ids)
                elif tool == lg.SUMMARIES_WRITE_OP:
                    snapshot = tw.summaries_snapshot
                else:
                    snapshot = tw.focus_snapshot if focus else tw.write_snapshot
                expected = snapshot(conn, ids)
                self._ledger_insert(conn, entry, response)
                if guard.denials:
                    _write_abort(conn, guard, tool)
                    return _write_denied(guard, "tool body")
                guard.allow_commit = True
                conn.commit()
                guard.allow_commit = False
            except BaseException as exc:
                guard.allow_commit = False
                if not isinstance(exc, Exception):
                    _write_abort(conn, guard, tool)
                    raise
                return failed(exc)

            def holds_it(connection) -> bool:
                return snapshot(connection, ids) == expected

            try:
                same = holds_it(conn)
            except Exception:  # noqa: BLE001 -- the commit is done; an unreadable read-back is indeterminate
                same = False
            verdict = self._ledger_verdict(conn, entry, same, holds_it)
            self._ledger_settle(conn, guard, entry, response, verdict)
            return {**response, "verdict": verdict}
        finally:
            try:
                if conn.in_transaction:
                    _write_abort(conn, guard, tool)
                self._tool_write_foreign_keys(conn, guard, False)
            except sqlite3.Error:
                logging.getLogger("engramd_owner").error("%s foreign_keys restore failed", tool, exc_info=True)
            if shadow_guard_before is not None:
                try:
                    _set_shadow_table_guard(conn, shadow_guard_before)
                except sqlite3.Error:
                    logging.getLogger("engramd_owner").error("%s defensive-mode restore failed", tool,
                                                             exc_info=True)

    def _tool_write_mark_shadow_tables(self, conn: sqlite3.Connection, guard: "_UseRewardGuard") -> None:
        """SQLite marks a virtual table's shadow tables when it parses the schema, and only if the module is loaded
        by then. This connection parses the schema before it loads vec0, so `vec_nodes_*` would be left open under
        defensive mode: have it parse the schema again, once."""
        if self._shadow_tables_marked or not self._fill_vec_state:
            return
        guard.allow_schema_reset = True
        try:
            conn.execute("PRAGMA writable_schema = RESET")
        finally:
            guard.allow_schema_reset = False
        self._shadow_tables_marked = True

    def _tool_write_foreign_keys(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", on: bool) -> None:
        guard.allow_fk_pragma = True
        try:
            conn.execute(f"PRAGMA foreign_keys = {'ON' if on else 'OFF'}")
        finally:
            guard.allow_fk_pragma = False

    @contextlib.contextmanager
    def _tool_post_commit_turn(self, until: float):
        """Yields True with `_tool_post_commit_lock` held, or False if it was not free by `until`."""
        held = self._tool_post_commit_lock.acquire(timeout=max(0.0, until - time.monotonic()))
        try:
            yield held
        finally:
            if held:
                self._tool_post_commit_lock.release()

    def _tool_write_finish(self, tw, entry, text: str, answer: dict, deadline: "float | None" = None,
                           block: "dict | None" = None, facts: "dict | None" = None) -> dict:
        """After the write (fresh or replayed), outside its transaction: run the deferred post-commit calls, read
        the reply's store-read fields, and render the reply. The server's ack carries no store access of its own.
        Once the write has committed, no answer from here may lose that fact: what raises is logged, and the answer
        carries `commit`."""
        tool = entry.method
        until = time.monotonic() + TOOL_POST_COMMIT_WAIT_SECONDS
        if deadline is not None:
            until = min(until, deadline - TOOL_POST_COMMIT_REPLY_RESERVE)
        if answer.get("status") != "ok":
            # A committed write whose reply cannot be given still owes its rebuilds.
            if tool in tw.POST_COMMIT_TOOLS and answer.get("commit") in ("committed", "committed_unverified"):
                try:
                    with self._tool_post_commit_turn(until) as held:
                        if held:
                            self._tool_write_reading(
                                tw, lambda conn: tw.run_post_commit(tw.ALL_REBUILDS, lock_deadline=until))
                        else:
                            logging.getLogger("engramd_owner").error(
                                "%s: the rebuilds of a committed write did not run (lock not free in time)", tool)
                            return {**answer, "detail": f"{answer.get('detail', '')}; the write is committed, and "
                                                        "its cache rebuilds were skipped (lock not free in time)"}
                except Exception as exc:  # noqa: BLE001 -- the committed refusal is the answer either way
                    logging.getLogger("engramd_owner").error(
                        "%s: the rebuilds of a committed write did not run (%s)", tool, type(exc).__name__,
                        exc_info=True)
            return answer
        result, verdict = answer["result"], answer.get("verdict")
        duplicate = bool(result.get("duplicate"))
        if "raw" in result:
            out = {"reply": result["raw"], "banner": result["finished"], "duplicate": False, "verdict": None}
            if "unblock_targets" in result:
                out["unblock_targets"] = result["unblock_targets"]
            return {"status": "ok", "result": out}
        try:
            params = json.loads(text)
            form = (result["form"] if "form" in result
                    else tw.minimal_form(tool, result["reply"], result["trace_index"]))

            def build(conn, run: bool):
                post_results = (tw.run_post_commit(result["post"], lock_deadline=until) if run
                                else [tw.skipped_step(call) for call in result["post"]])
                walk_until = time.monotonic() + TOOL_STRUCTURE_WALK_SECONDS
                if deadline is not None:
                    walk_until = min(walk_until, deadline - TOOL_POST_COMMIT_REPLY_RESERVE)
                stored = lg.agent_payload(tw.store_values(conn, tool, form, params, walk_until))
                return tw.render(tool, form, params, post_results, stored, block, facts)

            if result["post"]:
                with self._tool_post_commit_turn(until) as held:
                    reply = self._tool_write_reading(tw, lambda conn: build(conn, held))
            else:
                reply = self._tool_write_reading(tw, lambda conn: build(conn, True))
            rendered = json.dumps(reply)
        except Exception as exc:  # noqa: BLE001 -- committed: never the generic `internal_error`, which has no `commit`
            logging.getLogger("engramd_owner").error(
                "%s: the reply of a committed write could not be built (%s)", tool, type(exc).__name__, exc_info=True)
            return {**_df_rejection(
                "committed_reply_unbuildable",
                f"the write committed, but its reply could not be built ({type(exc).__name__})",
                "the change is committed: read the current state back, do not repeat the call"),
                "commit": "committed" if verdict == LEDGER_DURABLE else "committed_unverified", "verdict": verdict}
        out = {"status": "ok", "verdict": verdict,
               "result": {"reply": rendered, "banner": True, "duplicate": duplicate, "verdict": verdict}}
        if "commit" in answer:  # a create's replay of a row with no verdict (`_ledger_replay`)
            out["commit"] = answer["commit"]
        return out

    def _tool_write_reading(self, tw, fn):
        """`fn(conn)` with a fresh read-only connection that is also the one `_get_db` lends."""
        conn = self._ledger_fresh_connection()
        try:
            conn.row_factory = sqlite3.Row
            lent = tw.core.LentConnection.for_read(conn)
            with tw.core.lend_connection(lambda: lent):
                return fn(lent)
        finally:
            conn.close()

    def _use_reward_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", node_ids: list, action: str,
                            entry) -> dict:
        """The transaction body of `_handle_use_reward`; runs with the op allowlist installed and `_owner_lock` held."""
        def abort() -> None:
            _write_abort(conn, guard, "use_reward")

        def denied() -> dict:
            return _write_denied(guard, "use_reward")

        unique_ids = list(dict.fromkeys(node_ids))
        try:
            # The write transaction is opened up front, so the pre-op reads below are INSIDE it and a competing
            # direct writer is met here (busy) rather than half way through.
            conn.execute("BEGIN IMMEDIATE")
            # Independent of the shared function: each id's utility BEFORE the call (NULL = 0.0). Used only by the
            # monotone invariant after the commit; it does not recompute the Q-update.
            pre = self._use_reward_read_utility(conn, unique_ids)
            result = er.use_reward(conn, node_ids, action, memory_config=self._use_reward_memory_config)
            if guard.denials:
                abort()
                return denied()
            expected = self._use_reward_read_rows(conn, unique_ids)

            def ok_reply(rows: dict) -> dict:
                return {
                    "status": "ok",
                    "result": {
                        "updated": list(expected),
                        "bumped": result.bumped,
                        "restamped": result.restamped,
                        "restamp_error": result.restamp_error,
                        "rows": rows,
                        "duplicate": False,
                    },
                }

            self._ledger_insert(conn, entry, ok_reply(expected))
            if guard.denials:
                abort()
                return denied()
            guard.allow_commit = True
            conn.commit()
            guard.allow_commit = False
        except BaseException as exc:
            guard.allow_commit = False
            abort()
            if not isinstance(exc, Exception):
                raise  # SystemExit / GeneratorExit / injected async exceptions: rolled back, then propagated
            if guard.denials:
                return denied()
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, "use_reward", None,
                    "retry with the SAME request_id; if it persists check the store's disk and permissions")
            raise
        # COMMITTED. From here the write cannot be undone.
        try:
            def problems(rows: dict) -> list:
                parts = []
                bad = [nid for nid in dict.fromkeys([*expected, *rows]) if expected.get(nid) != rows.get(nid)]
                if bad:
                    parts.append(f"the committed row differs from the in-transaction one for id(s) {bad}")
                # The independent monotone invariant: a shared function that CLAIMS an update (bumped > 0) must have
                # moved every id whose pre-op utility was below 0.99 strictly upward. (>= 0.99 is exempt: 6-dp
                # rounding near 1.0 may legitimately leave the value unchanged; the parity cells own that region.)
                if result.bumped > 0:
                    stalled = [
                        nid for nid, row in rows.items()
                        if pre.get(nid, 0.0) < USE_REWARD_MONOTONE_FLOOR and (row["utility_score"] or 0.0) <= pre.get(nid, 0.0)
                    ]
                    if stalled:
                        parts.append(f"write did not land for id(s) {stalled} (utility_score did not move up from its pre-op value)")
                return parts

            actual = self._use_reward_read_rows(conn, unique_ids)
            found = problems(actual)
            verdict = self._ledger_verdict(
                conn, entry, not found, lambda fresh: not problems(self._use_reward_read_rows(fresh, unique_ids)))
            if verdict == LEDGER_DURABLE:
                response = ok_reply(actual)
            else:
                said = "; ".join(found) or "a fresh connection does not confirm the write"
                response = {**_df_rejection(
                    "readback_mismatch",
                    f"COMMITTED but UNVERIFIED: {said}; the commit cannot be undone",
                    "do not retry with a new request_id (it would bump again); retry with the SAME request_id to "
                    "replay this outcome, and inspect the named nodes"),
                    "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, response, verdict)
            return {**response, "verdict": verdict}
        except BaseException as exc:
            # ANY failure after the commit (a verification bug, MemoryError, a sqlite error on the re-read, SystemExit):
            # the commit stands, so the outcome is committed-but-UNVERIFIED, never a bare internal error and never a
            # silent retry-bumps-again. Recorded BEFORE anything propagates; the caller's finally still restores the
            # authorizer / busy_timeout and releases the lock.
            unverified = {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: the post-commit verification failed ({type(exc).__name__}); the commit stands and cannot be undone",
                "do not retry with a new request_id (it would bump again); retry with the SAME request_id to replay this outcome, and inspect the nodes"),
                "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, unverified, "indeterminate")
            if not isinstance(exc, Exception):
                raise
            return {**unverified, "verdict": "indeterminate"}

    # -- the owner's second write (#3856) --------------------------------------

    def _handle_advance_moment_cursor(self, params: dict, deadline: float) -> dict:
        """The typed `advance_moment_cursor` write (kind `write`). Wire: params exactly {person_id, from_cursor}; no
        request_id (the shared compare-and-set makes a replay harmless: a retry after COMMIT finds from + 1 and
        answers `stale` with it).

        Order: validate, touching no connection (`_moment_cursor_param_refusal`); then the shared `_owner_write`
        scaffold (the same wait budget, lock, displacement re-check, open-transaction refusal and busy-timeout
        switch as use_reward) with the op's own restrictive authorizer (`_moment_cursor_allows`); BEGIN IMMEDIATE,
        the SHARED `engram_moment_cursor.advance_moment_cursor`, COMMIT only when it applied (ROLLBACK otherwise:
        there is nothing to write), then the read-back (design 5.4) from the committed store.

        Outcomes: `ok` with {applied, cursor, reason} (an `applied: False` answer, `stale` / `not_person` /
        `not_object`, is a typed ANSWER, not a refusal); `write_denied`; `busy` (nothing committed, determinate);
        `advance_moment_cursor_write_failed` (rolled back); `readback_mismatch` (COMMITTED but unverified)."""
        refusal = _moment_cursor_param_refusal(params)
        if refusal is not None:
            return refusal
        person_id: str = params["person_id"]
        from_cursor: int = params["from_cursor"]
        return self._owner_write(
            "advance_moment_cursor", deadline, lambda: _UseRewardGuard(allows=_moment_cursor_allows),
            lambda conn, guard: self._advance_moment_cursor_execute(conn, guard, person_id, from_cursor),
            busy_remedy="retry once with the same from_cursor (nothing was written, so the retry runs fresh)")

    def _moment_cursor_readback(self, conn: sqlite3.Connection, person_id: str):
        """The person's cursor under the ONE cursor rule, read from the store (None if there is no current person
        row). Runs after COMMIT under the op allowlist; a test replaces it to perturb the post-commit value."""
        row = conn.execute(
            "SELECT " + emc.CURSOR_SQL_EXPR + " FROM nodes WHERE id = :id AND type = 'person' AND is_current = 1",
            {"id": person_id},
        ).fetchone()
        return None if row is None else row[0]

    def _advance_moment_cursor_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", person_id: str,
                                       from_cursor: int) -> dict:
        """The transaction body of `_handle_advance_moment_cursor`; runs with the op allowlist installed and
        `_owner_lock` held."""
        op = "advance_moment_cursor"
        try:
            # Opened up front so a competing direct writer is met here (busy) rather than half way through.
            conn.execute("BEGIN IMMEDIATE")
            result = emc.advance_moment_cursor(conn, person_id, from_cursor)
            if guard.denials:
                _write_abort(conn, guard, op)
                return _write_denied(guard, op)
            if result["applied"]:
                guard.allow_commit = True
                conn.commit()
                guard.allow_commit = False
            else:
                _write_abort(conn, guard, op)  # nothing to write: stale / not_person / not_object
        except BaseException as exc:
            guard.allow_commit = False
            _write_abort(conn, guard, op)
            if not isinstance(exc, Exception):
                raise  # SystemExit / GeneratorExit / injected async exceptions: rolled back, then propagated
            if guard.denials:
                return _write_denied(guard, op)
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, op, "retry once with the same from_cursor (nothing was written, so the retry runs fresh)",
                    "retry once with the same from_cursor; if it persists check the store's disk and permissions")
            raise
        if not result["applied"]:
            return {"status": "ok", "result": dict(result)}
        # COMMITTED. From here the write cannot be undone: every failure below is committed-but-UNVERIFIED.
        try:
            # The committed value is read under the ONE cursor rule, so the comparison is against that rule applied
            # to from + 1 too: at from = 2**53 - 1 the stored 2**53 is outside the window and reads as 0 (measured by
            # the range-edge cell), and that is a verified commit, not a mismatch.
            expected = emc.read_cursor(from_cursor + 1)
            actual = self._moment_cursor_readback(conn, person_id)
            if actual != expected:
                return {**_df_rejection(
                    "readback_mismatch",
                    f"COMMITTED but UNVERIFIED: the committed cursor reads {actual!r}, expected {expected}; the commit cannot be undone",
                    "do not blindly repeat; read the person's current cursor and decide (another writer may have advanced it)"),
                    "commit": "committed_unverified"}
            return {"status": "ok", "result": dict(result)}
        except BaseException as exc:
            if not isinstance(exc, Exception):
                raise
            return {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: the post-commit verification failed ({type(exc).__name__}); the commit stands and cannot be undone",
                "do not blindly repeat; read the person's current cursor and decide"),
                "commit": "committed_unverified"}

    # -- the unblock run (#4421) -----------------------------------------------------------------

    def _unblock_store(self) -> UnblockRunStore:
        return UnblockRunStore(self.engram_home / UNBLOCK_RUNS_FILENAME)

    def _unblock_write_op(self, op: str, params: dict, request_id, deadline: float, store_call) -> dict:
        """Shared body of the two unblock WRITES. Order: the request_id; then UNDER `_unblock_lock` the shared
        `_owner_write` scaffold (which takes `_owner_lock`: that order, never the reverse): the ledger lookup (a replay
        answers the ORIGINAL stored reply with `duplicate: True`, never a recomputed one; the same id with a different
        payload is refused), then `_unblock_execute`."""
        refusal = _fill_request_id_refusal(request_id)
        if refusal is not None:
            return refusal
        entry = lg.Entry(op, request_id, lg.params_digest(params))

        def reused() -> dict:
            return _df_rejection(
                "request_id_reused", "this request_id was already used for a different payload",
                "generate a fresh request_id per distinct operation; reuse one only to retry the SAME call")

        with self._unblock_lock:
            return self._owner_write(
                op, deadline, lambda: _UseRewardGuard(allows=_ledger_only_allows, records=True),
                lambda conn, guard: self._unblock_execute(conn, guard, entry, params["session_key"], store_call),
                intercept=lambda: self._ledger_lookup(entry, reused),
                busy_remedy="retry once with the SAME request_id (nothing was written, so the retry runs fresh)")

    def _unblock_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", entry, session: str,
                         store_call) -> dict:
        """The ledger row is inserted BEFORE the file write, in a transaction that stays open, and committed right after
        it. A bad state file or a failed write is refused and rolled back, so nothing is recorded and a retry runs."""
        op = entry.method
        written = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._ledger_insert(conn, entry, None)  # before the file: a store that cannot record it changes nothing
            if guard.denials:
                _write_abort(conn, guard, op)
                return _write_denied(guard, "unblock run")
            try:
                result = store_call(self._unblock_store(), self._unblock_now())
            except UnblockStateError as exc:
                _write_abort(conn, guard, op)
                return _unblock_state_rejection(exc)
            except OSError as exc:
                _write_abort(conn, guard, op)
                return _df_rejection(f"{op}_write_failed", f"the unblock-run file could not be written ({type(exc).__name__})",
                                     "retry with the SAME request_id; if it persists check the disk and permissions of ENGRAM_HOME")
            written = True
            response = {"status": "ok", "result": result}
            conn.execute(lg.SETTLE_SQL, (lg.encode_reply(op, response), lg.PENDING, *entry.key))
            guard.allow_commit = True
            conn.commit()
            guard.allow_commit = False
        except BaseException as exc:
            guard.allow_commit = False
            _write_abort(conn, guard, op)
            if not isinstance(exc, Exception):
                raise
            if written:
                return {**_df_rejection(
                    "readback_mismatch",
                    "COMMITTED but UNVERIFIED: the unblock-run file was written but its ledger row was not committed "
                    f"({type(exc).__name__})",
                    "retry with the SAME request_id; no record was stored, so the retry re-runs the op (a start "
                    "replaces its own run and names it in `replaced`; an end answers ended: null)"),
                    "commit": "committed_unverified", "verdict": "indeterminate"}
            if guard.denials:
                return _write_denied(guard, "unblock run")
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, op, "retry once with the SAME request_id (nothing was written, so the retry runs fresh)",
                    "retry with the SAME request_id; if it persists check the store's disk and permissions")
            raise

        def file_holds_it(_connection=None) -> bool:
            run = self._unblock_store().load()["runs"].get(session)
            return run == result["run"] if op == "cascade_unblock_start" else run is None

        try:
            same = file_holds_it()
        except Exception:
            same = False
        verdict = self._ledger_verdict(conn, entry, same, file_holds_it)
        if verdict != LEDGER_DURABLE:
            response = {**_df_rejection(
                "readback_mismatch",
                "COMMITTED but UNVERIFIED: the unblock run and its ledger row could not both be read back",
                "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and read "
                "the run with cascade_unblock_get"),
                "commit": "committed_unverified"}
        self._ledger_settle(conn, guard, entry, response, verdict)
        return {**response, "verdict": verdict}

    def _handle_cascade_unblock_start(self, params: dict, deadline: float, request_id=None) -> dict:
        """`cascade_unblock_start` (kind `write`): params exactly {session_key, targets, started_by}. ALWAYS replaces the
        session's run and names the replaced one (`replaced: null` when none)."""
        refusal = _unblock_params_refusal("cascade_unblock_start", params, frozenset({"session_key", "targets", "started_by"}))
        if refusal is not None:
            return refusal
        return self._unblock_write_op(
            "cascade_unblock_start", params, request_id, deadline,
            lambda store, now: store.start(params["session_key"], params["targets"], params["started_by"], now))

    def _handle_cascade_unblock_end(self, params: dict, deadline: float, request_id=None) -> dict:
        """`cascade_unblock_end` (kind `write`): params exactly {session_key}. Names the ended run, or `ended: null`."""
        refusal = _unblock_params_refusal("cascade_unblock_end", params, frozenset({"session_key"}))
        if refusal is not None:
            return refusal
        return self._unblock_write_op(
            "cascade_unblock_end", params, request_id, deadline, lambda store, now: store.end(params["session_key"], now))

    def _handle_cascade_unblock_get(self, params: dict, deadline: float) -> dict:
        """`cascade_unblock_get` (kind `read`: it never touches the store): params exactly {session_key, touch}. With
        touch=true a live run's expiry slides to now + 24 h (an idempotent file rewrite, safe to retry); an expired run is
        removed and reported ONCE in `expired`."""
        refusal = _unblock_params_refusal("cascade_unblock_get", params, frozenset({"session_key", "touch"}))
        if refusal is not None:
            return refusal
        with self._unblock_lock:
            try:
                result = self._unblock_store().get(params["session_key"], params["touch"], self._unblock_now())
            except UnblockStateError as exc:
                return _unblock_state_rejection(exc)
            except OSError as exc:
                return _df_rejection("cascade_unblock_get_failed",
                                     f"the unblock-run file could not be written ({type(exc).__name__})",
                                     "retry; if it persists check the disk and permissions of ENGRAM_HOME")
        return {"status": "ok", "result": result}

    def _handle_cascade_unblock_pending_count(self, params: dict, deadline: float) -> dict:
        """`cascade_unblock_pending_count` (kind `read`): params exactly {targets}; result {remaining_pending}, the
        count `engram_revision._cascade_pending_union` gives for them, and nothing else. It walks the store on the
        heavy tool-read lane's read-only connection; nothing is recorded."""
        refusal = _unblock_params_refusal("cascade_unblock_pending_count", params, frozenset({"targets"}))
        if refusal is not None:
            return refusal
        lane = self._heavy

        def stopping() -> dict:
            return _df_rejection("owner_stopping", "the owner is shutting down; its read path is closed",
                                 "retry once the owner has restarted")

        if self._client_read_gate is None or lane.closed:
            return stopping()
        try:
            core = _engram_core(self.engram_home)
            import engram_revision
        except ImportError as exc:
            return _df_rejection(
                "cascade_runtime_unavailable", f"the owner could not import the cascade walk: {type(exc).__name__}",
                "the owner's runtime is incomplete (engram_revision.py and engram_core.py must sit beside "
                "engramd_owner.py); reinstall the plugin and restart the owner")
        targets = list(params["targets"])

        def run(execution_deadline: float):
            if lane.closed:  # looked at again under `lane.lock`: `_retire_lane` may have run since the first look
                return stopping()
            try:
                conn, lent = self._tool_read_connection(core, lane)
            except Exception as exc:  # noqa: BLE001 -- refused by name
                return self._read_lane_unavailable(lane, exc)
            if conn is None:
                return stopping()
            refused_before = len(lent.refused_writes)
            stopped: list = []
            count = None
            _arm_read_deadline(conn, execution_deadline, stopped=stopped)
            try:
                with core.lend_connection(lambda: lent):
                    count = len(engram_revision._cascade_pending_union(
                        lent, targets, engram_revision._cascade_pending_ids(lent)))
            except sqlite3.OperationalError:
                raise  # `_run_client_read` maps an interrupt to the deadline rejection
            except Exception as exc:  # noqa: BLE001 -- a typed rejection, never a dropped connection
                logging.getLogger("engramd_owner").warning(
                    "cascade_unblock_pending_count: the walk raised %s", type(exc).__name__, exc_info=True)
            finally:
                conn.set_progress_handler(None, 0)
            if stopped:
                return self._read_deadline_rejection("the read was aborted at the request deadline")
            if count is None or len(lent.refused_writes) > refused_before:
                return _df_rejection("cascade_unblock_pending_count_failed", "the pending count could not be read",
                                     "see the owner log")
            return {"status": "ok", "result": {"remaining_pending": count}}

        failure, outcome = self._run_client_read(
            deadline, run, family="tool_read", lock=lane.lock, record_lockwait=False)
        return failure if failure is not None else outcome

    # -- the owner's third and fourth writes (#3879) ---------------------------------------------

    def _handle_fill_embeddings(self, params: dict, deadline: float, request_id=None) -> dict:
        """The typed `fill_embeddings` write (kind `write`). Wire: params exactly {model, items: [{node_id, vector}]},
        at most FILL_EMBEDDINGS_MAX_ITEMS items; `request_id` is the envelope's (see WIRE_REQUEST_ID_METHODS).

        Order: (1) validate EVERY item, touching no connection (`_fill_embeddings_param_refusal`): one bad item rejects
        the whole call with nothing written; (2) the request_id; (3) the model, against the OWNER'S OWN home config read
        through the same function the server uses (`engram_core._get_embedding_config`, the tool's exact expression):
        `model_mismatch` if it differs, so two vector spaces can never mix; (4) the shared `_owner_write` scaffold (the
        one wait budget, lock, displacement re-check, open-transaction refusal, busy-timeout switch) with this op's
        restrictive authorizer; UNDER THE LOCK a dedupe check by request_id (a replay answers the stored outcome with
        `duplicate: True`; the same id with a different payload is refused); BEGIN IMMEDIATE, the per-item
        compare-and-set `UPDATE nodes SET embedding = ? WHERE id = ? AND is_current = 1 AND embedding IS NULL`, the
        classification of every item, the best-effort vec mirror of the CHANGED rows only (own savepoint), COMMIT, then
        the read-back of every changed row.

        Outcomes: `ok` {filled, skipped_not_null, skipped_not_current_or_missing, vec_mirrored}; the four validation
        refusals; `write_denied`; `busy` (nothing committed); `fill_embeddings_write_failed` (rolled back);
        `readback_mismatch` (COMMITTED but unverified, recorded so a replay re-reports instead of re-writing)."""
        refusal, items = _fill_embeddings_param_refusal(params)
        if refusal is not None:
            return refusal
        refusal = _fill_request_id_refusal(request_id)
        if refusal is not None:
            return refusal
        model: str = params["model"]
        try:
            core = _engram_core(self.engram_home)
            store_model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
        except Exception as exc:
            return _fill_rejection(
                "model_config_unreadable", f"the store's embedding model could not be determined ({type(exc).__name__})",
                "fix the owner home's config.json (or the owner's runtime); nothing was written", reason="model_config_unreadable")
        if not isinstance(store_model, str) or model != store_model:
            return _fill_rejection(
                "model_mismatch", "'model' is not the store's configured embedding model",
                "embed with the model named in the owner home's config.json; two vector spaces must never mix",
                reason="model_mismatch")
        texts = [json.dumps(vector) for _nid, vector in items]
        work = [(nid, text, vector) for (nid, vector), text in zip(items, texts)]
        entry = lg.Entry("fill_embeddings", request_id, lg.params_digest(
            {"model": model, "items": [{"node_id": nid, "vector": vector} for nid, vector in items]}))

        def reused() -> dict:
            return _fill_rejection(
                "request_id_reused", "this request_id was already used for a different payload",
                "generate a fresh request_id per distinct operation; reuse one only to retry the SAME call")

        return self._owner_write(
            "fill_embeddings", deadline,
            lambda: _UseRewardGuard(allows=_fill_embeddings_allows, vec_allows=_fill_vec_phase_allows, records=True),
            lambda conn, guard: self._fill_embeddings_execute(conn, guard, work, entry),
            intercept=lambda: self._ledger_lookup(entry, reused))

    def _fill_vec_ready(self, conn: sqlite3.Connection):
        """The vec mirror's serializer (`sqlite_vec.serialize_float32`, what the direct path uses) if THIS connection
        can write `vec_nodes`, else None. Probed once per owner connection: import `sqlite_vec` and load vec0 onto the
        owner's connection (the one place this process loads an extension; the loader switches loading back off). A
        Python whose sqlite3 cannot enable extension loading (the macOS framework build) or an install without
        sqlite-vec yields None for the process lifetime, and every fill then acks `vec_mirrored: false`. A test
        replaces this method."""
        if self._fill_vec_state is None:
            try:
                import sqlite_vec
                conn.enable_load_extension(True)  # absent on a Python built without it: AttributeError -> unavailable
                try:
                    sqlite_vec.load(conn)
                finally:
                    conn.enable_load_extension(False)
                self._fill_vec_state = sqlite_vec.serialize_float32
            except Exception as exc:
                logging.getLogger("engramd_owner").info("fill_embeddings: vec0 unavailable on the owner connection (%s)",
                                                        type(exc).__name__)
                self._fill_vec_state = False
        return self._fill_vec_state or None

    def _fill_embeddings_readback(self, conn: sqlite3.Connection, ids) -> dict:
        """{id: stored embedding text (None if NULL or the row is gone)} for each of `ids`, read from the committed
        store (design 5.4). Runs after COMMIT under the op allowlist; a test replaces it to perturb the post-commit value."""
        out: dict = {}
        for nid in ids:
            row = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (nid,)).fetchone()
            out[nid] = None if row is None else row[0]
        return out

    def _fill_vec_mirror(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", changed, serialize) -> bool:
        """Mirror the CHANGED rows into `vec_nodes` (each row replaced in place, as the direct path does) inside the op's
        own SAVEPOINT. True iff every row was mirrored. ANY failure (the vec0 module or table missing, a locked
        table, a serializer error, or an authorizer denial of a vec statement) rolls back to the savepoint, drops the
        denials recorded since it opened (a vec denial degrades the mirror, it does not fail the fill) and returns
        False: the `nodes` writes stand and the ack says `vec_mirrored: false` (today's direct path swallows this)."""
        n_denied_before = len(guard.denials)
        sp = FILL_EMBEDDINGS_VEC_SAVEPOINT
        conn.execute(f"SAVEPOINT {sp}")
        guard.vec_phase = True  # opens AFTER the savepoint statement and closes in the finally: only the mirror's own statements
        try:
            from engram_core import _put_vec_row  # the owner has imported the core by now (`_engram_core`)

            for nid, _text, vector in changed:
                _put_vec_row(conn, nid, serialize(vector))
            conn.execute(f"RELEASE {sp}")
            return True
        except Exception as exc:
            logging.getLogger("engramd_owner").warning(
                "fill_embeddings: vec mirror failed (%s: %s); the embeddings are written, vec_nodes is not", type(exc).__name__, exc)
            conn.execute(f"ROLLBACK TO {sp}")
            conn.execute(f"RELEASE {sp}")
            del guard.denials[n_denied_before:]
            return False
        finally:
            guard.vec_phase = False

    def _fill_embeddings_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", work: list, entry) -> dict:
        """The transaction body of `_handle_fill_embeddings`; runs with the op allowlist installed and `_owner_lock`
        held. `work` is [(node_id, stored text, vector)]."""
        op = "fill_embeddings"
        changed: list = []
        not_null = missing = 0
        mirrored = False
        try:
            serialize = self._fill_vec_ready(conn)  # a Python-level probe: no SQL, before the transaction opens
            # Opened up front so a competing direct writer is met here (busy) rather than half way through.
            conn.execute("BEGIN IMMEDIATE")
            for nid, text, vector in work:
                cur = conn.execute(
                    "UPDATE nodes SET embedding = ? WHERE id = ? AND is_current = 1 AND embedding IS NULL", (text, nid))
                if cur.rowcount == 1:
                    changed.append((nid, text, vector))
                    continue
                row = conn.execute("SELECT is_current, embedding IS NULL FROM nodes WHERE id = ?", (nid,)).fetchone()
                if row is not None and row[0] == 1 and row[1] == 0:
                    not_null += 1  # current, and the CAS refused it: something already holds an embedding
                else:
                    missing += 1  # no such row, or not current
            mirrored = serialize is not None
            if serialize is not None and changed:
                mirrored = self._fill_vec_mirror(conn, guard, changed, serialize)
            response = {
                "status": "ok",
                "result": {
                    "filled": len(changed),
                    "skipped_not_null": not_null,
                    "skipped_not_current_or_missing": missing,
                    "vec_mirrored": bool(mirrored),
                },
            }
            self._ledger_insert(conn, entry, response)
            if guard.denials:
                _write_abort(conn, guard, op)
                return _write_denied(guard, op)
            guard.allow_commit = True
            conn.commit()
            guard.allow_commit = False
        except BaseException as exc:
            guard.allow_commit = False
            _write_abort(conn, guard, op)
            if not isinstance(exc, Exception):
                raise  # SystemExit / GeneratorExit / injected async exceptions: rolled back, then propagated
            if guard.denials:
                return _write_denied(guard, op)
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, op, "retry once with the SAME request_id (nothing was written, so the retry runs fresh)",
                    "retry with the SAME request_id; if it persists check the store's disk and permissions")
            raise
        # COMMITTED. From here the write cannot be undone: every failure below is committed-but-UNVERIFIED.
        try:
            ids = [nid for nid, _t, _v in changed]

            def differing(connection) -> list:
                actual = self._fill_embeddings_readback(connection, ids) if ids else {}
                return [nid for nid, text, _v in changed if actual.get(nid) != text]

            bad = differing(conn)
            verdict = self._ledger_verdict(conn, entry, not bad, lambda fresh: not differing(fresh))
            if verdict != LEDGER_DURABLE:
                said = (f"the committed embedding differs from the one written for id(s) {bad}" if bad
                        else "a fresh connection does not confirm the write")
                response = {**_df_rejection(
                    "readback_mismatch", f"COMMITTED but UNVERIFIED: {said}; the commit cannot be undone",
                    "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and inspect the named nodes"),
                    "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, response, verdict)
            return {**response, "verdict": verdict}
        except BaseException as exc:
            unverified = {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: the post-commit verification failed ({type(exc).__name__}); the commit stands and cannot be undone",
                "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and inspect the nodes"),
                "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, unverified, "indeterminate")
            if not isinstance(exc, Exception):
                raise
            return {**unverified, "verdict": "indeterminate"}

    # -- the owner's seventh write (#4651 part A, slice A2) -----------------------------------------------------------

    def _publish_prepared_flag_refusal(self) -> "dict | None":
        """None iff `engramd.repair_embeddings_via_owner` is the JSON boolean `true` in THIS owner's own config.json,
        read fresh through `engramd_owner_flags.flag_on` (the one definition of "on"). EVERY other outcome (a missing key,
        a string, a number, null, an absent, malformed, non-object or non-regular config, and any error from the read
        itself) is OFF and refuses: the gate fails CLOSED, so an unreadable config is never a way to turn it on.
        The flags module is imported HERE, lazily and outside the `try`: the owner's import set (and its start-up) does
        not change, and a missing module is a loud failure of the call, not a silent `flag_off`."""
        import engramd_owner_flags as eof

        try:
            on = eof.flag_on(PUBLISH_PREPARED_FLAG_KEY, self.engram_home / "config.json")
        except Exception:
            on = False
        if on is True:
            return None
        return _df_rejection(
            "flag_off",
            f"engramd.{PUBLISH_PREPARED_FLAG_KEY} is not on in this owner's own config.json (JSON true only; a missing "
            "key, another value or an unreadable config is off); the owner refuses this op because the caller's route "
            "is stale, not because a consent is missing",
            f"do not retry: with the flag off the repair tool publishes in-process; to route through the owner set "
            f"engramd.{PUBLISH_PREPARED_FLAG_KEY} to true in config.json and start the repair again from a fresh preview")

    def _publish_vec_gate(self, conn: sqlite3.Connection) -> "tuple[dict | None, object]":
        """The vec gate, in ONE small function so it can be removed (the ruling on keeping it is Borges's): -> (refusal |
        None, serializer | None). If the store has a `vec_nodes` table and THIS connection cannot write it (vec0 is not
        loadable here), the WHOLE call is refused up front as `vec_unavailable`, with nothing written: the strict
        primitive would otherwise answer every row `pending`. No `vec_nodes` table at all is not refused: the primitive's
        own no-mirror rules apply. Runs under `_owner_lock` before `BEGIN IMMEDIATE`; the serializer is None when
        there is no vec store."""
        has_vec = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_nodes'").fetchone() is not None
        if not has_vec:
            return None, None
        serialize = self._fill_vec_ready(conn)
        if serialize is None:
            return _df_rejection(
                "vec_unavailable",
                "the store has a vec_nodes table but this owner's connection cannot write it (vec0 is not loadable here); "
                "nothing was written",
                "install sqlite-vec for the owner's Python, or repair with the flag off so the repair tool writes in-process"), None
        return None, serialize

    def _handle_publish_prepared_embeddings(self, params: dict, deadline: float, request_id=None) -> dict:
        """`regen_embeddings_via_owner` routes the writes that FILL vectors that are missing; `repair_embeddings_via_owner`,
        the flag this op is gated by, routes the one-time repair that REWRITES vectors that already exist, and only after
        the repair tool's explicit apply.

        The typed `publish_prepared_embeddings` write (kind `write`). Wire: params exactly {epoch: {model, dimension,
        normalisation}, items: [{node_id, vector, text_sha256}]}, 1 to PUBLISH_PREPARED_MAX_ITEMS items; `request_id` is
        the envelope's (see WIRE_REQUEST_ID_METHODS). The op publishes already-encoded vectors through the ONE shared
        primitive (`engram_embedding_publish.publish_embedding`, prepared mode), per item, in request order, in one
        transaction; the owner never encodes, and adds no second validator and no second debt-clearer.

        The flag guarantee is per CALL, not per statement: the flag is read fresh from this owner's own config on every
        call (never latched, never a caller value or an environment override), and a flag turned OFF mid-call does not
        abort that call. OFF, or any unreadable state, refuses `flag_off` (route integrity, a stale caller; not consent)
        before the params are validated and before the store is touched.

        Order: (1) the flag gate; (2) validate EVERY item, touching no connection (one bad item refuses the whole call,
        nothing written); (3) the request_id; (4) the shared `_owner_write` scaffold with this op's own restrictive
        authorizer (the vec0 family admitted EXACTLY as measured), installed BEFORE `BEGIN IMMEDIATE` and restored on every exit; UNDER THE LOCK a dedupe check
        by request_id (a replay answers the stored outcome with `duplicate: True`; the same id with a different payload is
        refused), the vec gate (`vec_unavailable`), BEGIN IMMEDIATE, the primitive per item, COMMIT, then the READ-BACK of
        every `refreshed` item's `nodes.embedding` text and its vec bytes.

        The epoch is compared per item by the primitive (a mismatch is that item's `deferred / epoch_changed`); there is
        no whole-call model mismatch. The store's current epoch is read ONCE per call and handed to the primitive; if it
        cannot be read, every item is `deferred / check_failed` (the call is still `ok`, nothing written), and an
        exception inside any other prepared check defers that one item the same way. A vector must be finite, within
        the float32 range and of a non-zero norm that does not overflow float32 arithmetic, else that item defers
        (`deferred / invalid_vector`; the call is still `ok`, the other items refresh); an int vector is stored as sent. Outcomes: `ok` {items: [{node_id, status, reason, vector_changed, mirror_changed, debt_cleared}],
        counts: {refreshed, pending, deferred}}; `flag_off`; `invalid_params`; `vec_unavailable`; `write_denied` (the
        whole op rolled back); `busy` (nothing committed); `publish_write_failed` (rolled back, a failed COMMIT included;
        retry with the SAME request_id); `readback_mismatch` (COMMITTED but unverified, recorded so a replay re-reports
        instead of re-writing).

        RETRYING `pending` ITEMS: a replay of a request that returned `ok` answers the STORED outcome, `pending` items
        included, flagged `duplicate: True`; nothing is retried. To retry pending items the caller sends a FRESH
        request_id. The same-id retry rule is for `readback_mismatch` and for an indeterminate outcome (no answer at
        all), and for `publish_write_failed`, which recorded nothing so the same id runs fresh; it is never for an `ok`."""
        refusal = self._publish_prepared_flag_refusal()
        if refusal is not None:
            return refusal
        # Lazy, after the flag gate: engram_core is large and the owner's start-up must not pay for it. The primitive's
        # `EMBED_DIMENSION` is THE dimension constant (no third literal here).
        _engram_core(self.engram_home)
        import engram_embedding_publish as pub

        refusal, epoch, items = _publish_prepared_param_refusal(params, pub.EMBED_DIMENSION)
        if refusal is not None:
            return refusal
        refusal = _fill_request_id_refusal(request_id)
        if refusal is not None:
            return refusal
        entry = lg.Entry("publish_prepared_embeddings", request_id, lg.params_digest(params))
        prepared_epoch = pub.EmbeddingEpoch(
            model=epoch["model"], dimension=epoch["dimension"], normalisation=epoch["normalisation"])

        def reused() -> dict:
            return _fill_rejection(
                "request_id_reused", "this request_id was already used for a different payload",
                "generate a fresh request_id per distinct operation; reuse one only to retry the SAME call")

        return self._owner_write(
            "publish", deadline, lambda: _UseRewardGuard(allows=_publish_prepared_embeddings_allows, records=True),
            lambda conn, guard: self._publish_prepared_execute(conn, guard, pub, prepared_epoch, items, entry),
            intercept=lambda: self._ledger_lookup(entry, reused))

    def _publish_prepared_readback(self, conn: sqlite3.Connection, ids, has_vec: bool) -> dict:
        """{id: (stored `nodes.embedding` text, stored `vec_nodes` bytes)} for each of `ids`, read from the committed
        store (None where NULL or the row is gone; the vec bytes are None when there is no vec store). Runs after COMMIT
        under the op allowlist; a test replaces it to perturb the post-commit value."""
        out: dict = {}
        for nid in ids:
            row = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (nid,)).fetchone()
            vbytes = None
            if has_vec:
                mirror = conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (nid,)).fetchone()
                vbytes = None if mirror is None else bytes(mirror[0])
            out[nid] = (None if row is None else row[0], vbytes)
        return out

    def _publish_prepared_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", pub, epoch, items: list,
                                  entry) -> dict:
        """The transaction body of `_handle_publish_prepared_embeddings`; runs with the op allowlist installed and
        `_owner_lock` held. `items` is [(node_id, vector, text_sha256)]."""
        op = "publish"
        results: list = []
        serialize = None
        try:
            refusal, serialize = self._publish_vec_gate(conn)  # before the transaction: a refusal writes nothing
            if refusal is not None:
                return refusal
            # Opened up front so a competing direct writer is met here (busy) rather than half way through.
            conn.execute("BEGIN IMMEDIATE")
            # The store's current epoch is read ONCE for the whole batch (it re-reads config.json from disk) and handed
            # to the primitive. An unreadable epoch (a corrupt config) makes EVERY item `deferred / check_failed`: the
            # call is still `ok` and nothing is written.
            try:
                epoch_now = pub.current_epoch()
            except Exception:
                epoch_now = None
            for nid, vector, sha in items:
                if epoch_now is None:
                    results.append(pub.PublishResult(node_id=nid, status="deferred", reason="check_failed",
                                                     vector_changed=None, mirror_changed=None, debt_cleared=False, warning=None))
                    continue
                results.append(pub.publish_embedding(
                    conn, nid, prepared=pub.PreparedVector(vector=vector, text_sha256=sha, epoch=epoch), epoch=epoch_now))
                if guard.denials:
                    break
            counts = {"refreshed": 0, "pending": 0, "deferred": 0}
            for r in results:
                counts[r.status] += 1
            response = {
                "status": "ok",
                "result": {
                    "items": [
                        {"node_id": r.node_id, "status": r.status, "reason": r.reason,
                         "vector_changed": r.vector_changed, "mirror_changed": r.mirror_changed,
                         "debt_cleared": r.debt_cleared}
                        for r in results
                    ],
                    "counts": counts,
                },
            }
            if not guard.denials:
                self._ledger_insert(conn, entry, response)
            if guard.denials:
                _write_abort(conn, guard, op)
                return _write_denied(guard, op)
            guard.allow_commit = True
            conn.commit()
            guard.allow_commit = False
        except BaseException as exc:
            guard.allow_commit = False
            _write_abort(conn, guard, op)
            if not isinstance(exc, Exception):
                raise  # SystemExit / GeneratorExit / injected async exceptions: rolled back, then propagated
            if guard.denials:
                return _write_denied(guard, op)
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, op, "retry once with the SAME request_id (nothing was written, so the retry runs fresh)",
                    "retry with the SAME request_id; if it persists check the store's disk and permissions")
            raise
        # COMMITTED. From here the write cannot be undone: every failure below is committed-but-UNVERIFIED.
        try:
            vectors = {nid: vector for nid, vector, _sha in items}
            ids = [r.node_id for r in results if r.status == "refreshed"]

            def differing(connection) -> list:
                actual = self._publish_prepared_readback(connection, ids, serialize is not None) if ids else {}
                return [
                    nid for nid in ids
                    if actual.get(nid) != (json.dumps(vectors[nid]), serialize(vectors[nid]) if serialize is not None else None)
                ]

            def fresh_ok(connection) -> bool:
                if serialize is not None:  # the fresh connection needs vec0 to read the mirror
                    import sqlite_vec
                    connection.enable_load_extension(True)
                    sqlite_vec.load(connection)
                    connection.enable_load_extension(False)
                return not differing(connection)

            bad = differing(conn)
            verdict = self._ledger_verdict(conn, entry, not bad, fresh_ok)
            if verdict != LEDGER_DURABLE:
                said = (f"the committed embedding or its vec mirror differs from the one written for id(s) {bad}" if bad
                        else "a fresh connection does not confirm the write")
                response = {**_df_rejection(
                    "readback_mismatch", f"COMMITTED but UNVERIFIED: {said}; the commit cannot be undone",
                    "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and inspect the named nodes"),
                    "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, response, verdict)
            return {**response, "verdict": verdict}
        except BaseException as exc:
            unverified = {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: the post-commit verification failed ({type(exc).__name__}); the commit stands and cannot be undone",
                "do not retry with a new request_id; retry with the SAME request_id to replay this outcome, and inspect the nodes"),
                "commit": "committed_unverified"}
            self._ledger_settle(conn, guard, entry, unverified, "indeterminate")
            if not isinstance(exc, Exception):
                raise
            return {**unverified, "verdict": "indeterminate"}

    def _handle_finish_embedding_regen(self, params: dict, deadline: float) -> dict:
        """The typed `finish_embedding_regen` write (kind `write`). Wire: params exactly {processed, embedded, skipped,
        failed, embedder_available}: four non-negative ints and a real bool. `embedder_available` is the TOOL's probe
        of the embedder it just used; the owner passes it to the core finalize and NEVER probes an embedder itself
        (that would import sentence_transformers / torch into this process, and could pick a different cause than the
        direct path). No request_id: a replay re-runs an idempotent rebuild and flag write.

        Validate (touching no connection); import `engram_core` / `engram_backup` lazily (they are large / only this op
        needs them); then the shared `_owner_write` scaffold with this op's authorizer and ONE transaction: the FTS
        rebuild on the owner's connection (`engram_backup.rebuild_fts_index_on_conn`, the one body the path-taking
        function also runs), then exactly today's tool-tail branch through the SAME core functions with
        `respect_lease=True` (no second copy of the lease logic): ALWAYS `_finalize_embedding_restore_flag`, whose fresh
        skip-aware recount clears the flag when no embeddable NULL remains and sets it otherwise. The owner never
        branches on the client's `processed` (a stale or lying `processed == 0` must not clear a flag over real
        NULLs; in every honest case the tool's own count 0 means recount 0, so this equals the direct path). The core function's own COMMIT is the transaction's commit
        (the only one the op allows). Read-back: the FTS doc count equals the count of indexable `nodes` rows, and the
        `embedding_restore_state` row is what the branch can have written.

        Outcomes: `ok` {fts_rows, restore_state}; `write_denied`; `busy`; `finish_embedding_regen_write_failed` (the
        whole op rolled back, the FTS rebuild included); `readback_mismatch` (COMMITTED but unverified)."""
        refusal = _finish_embedding_regen_param_refusal(params)
        if refusal is not None:
            return refusal
        counts = {k: params[k] for k in ("processed", "embedded", "skipped", "failed")}
        try:
            core = _engram_core(self.engram_home)
            import engram_backup
        except ImportError as exc:
            return _df_rejection(
                "finish_embedding_regen_runtime_unavailable", f"the owner's runtime lacks a module this op needs ({type(exc).__name__})",
                "owner install fault: the owner's runtime is incomplete")
        return self._owner_write(
            "finish_embedding_regen", deadline, lambda: _UseRewardGuard(allows=_finish_embedding_regen_allows),
            lambda conn, guard: self._finish_embedding_regen_execute(
                conn, guard, counts, core, engram_backup, embedder_available=params["embedder_available"]),
            busy_remedy="retry once (nothing was written, so the retry runs fresh)")

    def _finish_embedding_regen_readback(self, conn: sqlite3.Connection) -> dict:
        """{fts_rows, state} read from the committed store: the FTS index's document count (None if there is no
        `nodes_fts`) and the `embedding_restore_state` row (None if absent). A test replaces it to perturb either."""
        has_fts = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes_fts'").fetchone()
        fts_rows = conn.execute("SELECT COUNT(*) FROM nodes_fts_docsize").fetchone()[0] if has_fts else None
        row = conn.execute(
            "SELECT not_fully_restored, null_count, cause, updated_at FROM embedding_restore_state WHERE singleton_key = 1"
        ).fetchone()
        return {"fts_rows": fts_rows, "state": None if row is None else tuple(row)}

    @staticmethod
    def _restore_state_is_what_the_branch_wrote(pre, actual) -> bool:
        """The restore row after the branch is one the branch can have written: a fresh foreign lease left it
        EXACTLY as it was; else the cleared shape; else the set shape with a real cause (the finalize recount decides
        which; the client's `processed` never does)."""
        if actual is None:
            return False
        if pre is not None and pre[2] == "regeneration-running" and tuple(actual) == tuple(pre):
            return True  # respect_lease: a fresh lease held by someone else was not overwritten
        cleared = actual[0] == 0 and actual[1] == 0 and actual[2] is None
        return cleared or (actual[0] == 1 and actual[1] > 0 and actual[2] in ("per-node-failures", "embedder-unavailable"))

    def _finish_embedding_regen_execute(self, conn: sqlite3.Connection, guard: "_UseRewardGuard", counts: dict, core, backup,
                                        *, embedder_available: bool) -> dict:
        """The transaction body of `_handle_finish_embedding_regen`; runs with the op allowlist installed and
        `_owner_lock` held. `embedder_available` is the tool's probe, handed to the core finalize as given."""
        op = "finish_embedding_regen"
        try:
            conn.execute("BEGIN IMMEDIATE")
            backup.rebuild_fts_index_on_conn(conn, str(self.store_path))
            # EXPECTED fts rows: an independent count of the rows the index must hold (the shared partition predicate).
            expected_fts = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes_fts'").fetchone():
                node_cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
                _exclude, indexable = backup._fts_row_predicates(node_cols)
                expected_fts = conn.execute(
                    "SELECT COUNT(*) FROM nodes" + (f" WHERE {indexable}" if indexable else "")).fetchone()[0]
            core._ensure_embedding_restore_state_table(conn)
            pre = conn.execute(
                "SELECT not_fully_restored, null_count, cause, updated_at FROM embedding_restore_state WHERE singleton_key = 1"
            ).fetchone()
            # The core function COMMITS (its own write path): that commit is this transaction's, the FTS rebuild included.
            guard.allow_commit = True
            try:
                # ALWAYS the recount path: `processed` is the client's claim and decides nothing here. The core finalize
                # clears when its fresh skip-aware recount is 0 and sets the flag otherwise (cause from the tool's probe).
                core._finalize_embedding_restore_flag(
                    conn, dict(counts), respect_lease=True, embedder_available=embedder_available)
            finally:
                guard.allow_commit = False
            if guard.denials:
                _write_abort(conn, guard, op)
                return _write_denied(guard, op)
            if conn.in_transaction:
                guard.allow_commit = True
                try:
                    conn.commit()
                finally:
                    guard.allow_commit = False
        except BaseException as exc:
            guard.allow_commit = False
            _write_abort(conn, guard, op)
            if not isinstance(exc, Exception):
                raise  # SystemExit / GeneratorExit / injected async exceptions: rolled back, then propagated
            if guard.denials:
                return _write_denied(guard, op)
            if isinstance(exc, sqlite3.Error):
                return _write_sqlite_error(
                    exc, op, "retry once (nothing was written, so the retry runs fresh)",
                    "retry once; if it persists check the store's disk and permissions")
            raise
        # COMMITTED. From here the write cannot be undone: every failure below is committed-but-UNVERIFIED.
        try:
            actual = self._finish_embedding_regen_readback(conn)
            problems = []
            if actual["fts_rows"] != expected_fts:
                problems.append(f"the FTS index holds {actual['fts_rows']} documents, expected {expected_fts}")
            if not self._restore_state_is_what_the_branch_wrote(pre, actual["state"]):
                problems.append("the embedding_restore_state row is not what the branch wrote")
            if problems:
                return {**_df_rejection(
                    "readback_mismatch", "COMMITTED but UNVERIFIED: " + "; ".join(problems) + "; the commit cannot be undone",
                    "inspect the FTS index and the restore-state row; re-running the op is safe (a rebuild and a flag write)"),
                    "commit": "committed_unverified"}
            state = actual["state"]
            return {"status": "ok", "result": {"fts_rows": actual["fts_rows"] or 0, "restore_state": None if state is None else state[2]}}
        except BaseException as exc:
            if not isinstance(exc, Exception):
                raise
            return {**_df_rejection(
                "readback_mismatch",
                f"COMMITTED but UNVERIFIED: the post-commit verification failed ({type(exc).__name__}); the commit stands and cannot be undone",
                "inspect the FTS index and the restore-state row; re-running the op is safe"),
                "commit": "committed_unverified"}

    def _read_deadline_rejection(self, detail: str) -> dict:
        return {
            "status": "rejected",
            "reason": "deadline_exceeded",
            "detail": detail,
            "remedy": "retry the read; if it keeps overrunning the statement or the store is too slow for the request deadline",
        }

    def _handle_read(self, params: dict, deadline: float) -> dict:
        """The client-facing `read` method (U4d, #3197; contract 1.1).

        Wire: params = {"sql": <str>, "args": <list>} (D1: the client sends the
        SQL literal itself, which the committed read-template list is matched
        against byte-for-byte); reply `ok` carries `result` = the rows as JSON lists in
        SQLite's own order (D2). Cell types None/int/float/str only: a bytes
        cell is `rejected` / `unsupported_value_type`, never encoded or dropped.

        Routing (test 22): the ONLY object this touches is
        `self._client_read_gate`, which holds only `_client_read_conn`. Never
        `_owner_conn`, never `_owner_lock`.

        Deadline: execution stops READ_RESPONSE_RESERVE before the request
        deadline so the `deadline_exceeded` rejection can still be delivered;
        the wait for the shared read connection is bounded by the same instant.
        """
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }
        sql = params.get("sql")
        args = params.get("args", [])
        if isinstance(args, list):
            args = tuple(args)
        # A non-list `args` is passed through as-is: the template list's own check
        # refuses it as `invalid_parameter` (one source of refusal reasons).
        failure, outcome = self._run_client_read(
            deadline, lambda execution_deadline: gate.execute(sql, args, deadline=execution_deadline),
            family=lambda: self._lockwait.family_for_sql(sql),
        )
        if failure is not None:
            return failure
        if isinstance(outcome, rr.Rejected):
            return outcome.as_wire()
        # Serialize once (#3678 cut 2): sized and sent from the same fragments.
        reply, _counted = _render_read_rows(outcome)
        return reply

    def _lockwait_record(self, family, outcome: str, wait_ms: float = 0.0) -> None:
        """#4234: bump the read-lock wait counters. Never raises into a request: a counter problem is
        logged once and the read goes on. `family` may be a zero-arg callable, resolved here (after the
        lock is released) so the template-key hash is not paid while a queued read waits."""
        try:
            if callable(family):
                family = family()
            self._lockwait.record(family, outcome, wait_ms)
        except Exception as exc:  # noqa: BLE001
            if not self._lockwait_log_failed:
                self._lockwait_log_failed = True
                logging.getLogger("engramd_owner").warning(
                    "lockwait counter failed (%s: %s); reads are unaffected", type(exc).__name__, exc)

    def _run_client_read(
        self, deadline: float, run, family=LOCKWAIT_OTHER_FAMILY, *, lock=None, record_lockwait: bool = True,
        max_wait: "float | None" = None, busy: "dict | None" = None, on_held=None,
    ) -> "tuple[dict | None, object]":
        """The lock / deadline / error tail shared by seven methods:
        `read`, `df`, `chain`, `confidence_by_type`, `user_version`, `store_class` and (#5297, with `lock` and
        `record_lockwait=False`) the tool-read methods, which wait on their lane's lock
        and are not counted in the client-read lock-wait rollups.
        -> (failure_reply, outcome): `failure_reply` is a rejection dict (no time
        left, deadline abort, or a SQLite error) and `outcome` is then None;
        otherwise `failure_reply` is None and `outcome` is whatever
        `run(execution_deadline)` returned, computed under
        `self._client_read_lock` (or `lock`).

        #5297: `max_wait` bounds the wait for the lock below the request deadline; `busy` is the rejection to give
        when the lock was not acquired (None = the deadline rejection); `on_held(seconds)` is told, after the
        release, how long the lock was held, by `_hold_clock`."""
        lock = self._client_read_lock if lock is None else lock
        record = self._lockwait_record if record_lockwait else (lambda *_a, **_k: None)
        execution_deadline = deadline - READ_RESPONSE_RESERVE
        remaining = execution_deadline - time.monotonic()
        no_time_detail = "no execution time was left inside the request deadline (after reserving time to deliver the response)"
        if remaining <= 0:
            record(family, "no_time")  # rejected BEFORE the acquire: no lock wait happened (#4234)
            return self._read_deadline_rejection(no_time_detail), None
        marks = self._current_marks()
        wait_started = time.monotonic()
        acquired = lock.acquire(timeout=remaining if max_wait is None else min(remaining, max_wait))
        acquired_at = time.monotonic()
        wait_ms = (acquired_at - wait_started) * 1000.0  # #4234: the acquire itself, nothing else
        if marks is not None:  # #4271: the same two reads, not a second clock pair
            marks.lock_section(acquired, wait_started, acquired_at)
        if not acquired:
            record(family, "timed_out", wait_ms)
            return (self._read_deadline_rejection(no_time_detail) if busy is None else busy), None
        held_from = None if on_held is None else self._hold_clock()
        try:
            try:
                return None, run(execution_deadline)
            except sqlite3.OperationalError as exc:
                # sqlite3.SQLITE_INTERRUPT and exc.sqlite_errorcode are Python
                # 3.11 additions (3.10.7+ is supported): no bare access here.
                # 9 is SQLITE_INTERRUPT; "interrupted" is the < 3.11 fallback.
                if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_INTERRUPT", 9) \
                        or str(exc) == "interrupted":
                    return self._read_deadline_rejection("the read was aborted at the request deadline"), None
                return self._read_failed(exc), None
            except sqlite3.Error as exc:  # incl. DataError: a cell over SQLITE_LIMIT_LENGTH
                return self._read_failed(exc), None
        finally:
            if marks is not None:
                marks.lock_released()
            lock.release()
            if on_held is not None:
                on_held(self._hold_clock() - held_from)
            # #4234: runs on the request thread AFTER the lock release and BEFORE the reply is sent. The
            # family resolution (a sha256 of the SQL, for `read`) and the integer increments are CPU-only,
            # no I/O: near-zero cost on the request path, not zero.
            record(family, "acquired", wait_ms)

    # -- the tool-read methods (#5297, S-3a; #5438, S-3b of #2652) -----------------------------------------

    def _tool_read_runtime_unavailable(self, exc: Exception) -> dict:
        logging.getLogger("engramd_owner").warning("tool read: engram_tool_reads could not be imported: %s", exc)
        return {
            "status": "rejected",
            "reason": "tool_read_runtime_unavailable",
            "detail": f"the owner could not import its tool-read runtime: {type(exc).__name__}",
            "remedy": "the owner's runtime is incomplete (engram_tool_reads.py, engram_core.py and the family modules must sit beside engramd_owner.py); reinstall the plugin and restart the owner",
        }

    def _tool_read_body_failed(self, name: str, exc: BaseException) -> dict:
        """A tool body raised. The wire carries the exception TYPE and a FIXED message; the detail (which can name
        paths or row data) goes to the owner's log only, the same no-detail-on-the-wire rule as the pack routes."""
        if name in INTERNAL_READ_METHODS:
            # The exception's text and traceback are not logged: its message could quote a parameter, and a read of
            # this kind is given the caller's own text. No flag governs it, so the remedy names none.
            logging.getLogger("engramd_owner").warning("tool read %s: the body raised %s", name, type(exc).__name__)
            return {
                "status": "rejected",
                "reason": "tool_read_body_failed",
                "detail": f"{type(exc).__name__}: the read body raised; the owner log holds the exception type only",
                "remedy": "see the owner log",
            }
        logging.getLogger("engramd_owner").warning(
            "tool read %s: the body raised %s: %s", name, type(exc).__name__, exc, exc_info=exc)
        return {
            "status": "rejected",
            "reason": "tool_read_body_failed",
            "detail": f"{type(exc).__name__}: the tool body raised; the detail is in the owner log",
            "remedy": "see the owner log; set engramd."
                      + ("embedding_reads_via_owner" if name in EMBEDDING_READ_METHODS else "tool_reads_via_owner")
                      + " to false in config.json to run the tool in the server process meanwhile",
        }

    def _tool_read_write_refused(self, name: str, refused) -> dict:
        """A body tried to WRITE (or to roll back, or to run a script) on the read lender: the lender refused it at the
        statement, so nothing was written. A rejection of its own, distinct from a body that raised."""
        logging.getLogger("engramd_owner").warning(
            "tool read %s: refused %d write attempt(s) on the read connection: %s", name, len(refused),
            "; ".join(f"{sql!r}" for sql, *_ in refused[:3]))
        return {
            "status": "rejected",
            "reason": "tool_read_write_refused",
            "detail": f"{name} tried to write on the read-only connection; the statement was refused and nothing was written",
            "remedy": "this is a defect in the tool body (a read tool must not write); see the owner log",
        }

    def _tool_read_connection(self, core, lane: _ToolReadLane):
        """The lazily opened connection of `lane` and its read lender. Called with `lane.lock` held.
        (None, None) when the lane was retired while the connection was being opened: the caller answers
        `owner_stopping`."""
        if lane.conn is None:
            conn = sqlite3.connect(str(self.store_path), check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row  # the bodies read columns by name, as `_get_db()`'s connection does
                vec_loaded = _load_tool_read_vec(core, conn, lane.name)  # before the authorizer goes on
                lent = core.LentConnection.for_read(conn)  # query_only=ON, the authorizer allowlist, the verb check
            except BaseException:
                conn.close()
                raise
            lane.conn, lane.lent = conn, lent
            lane.vec_failed = not vec_loaded
            # #5579: `_retire_lane` sets `closed` before it takes `conn`, so if it gave up on `lane.lock` while
            # this opened, either it saw the connection or this look sees `closed`.
            if lane.closed:
                lane.conn = lane.lent = None
                if self._displaced:
                    _DISPLACED_CONNECTIONS_KEEPALIVE.append(conn)  # never closed, as in `_retire_lane`
                else:
                    conn.close()
                return None, None
        return lane.conn, lane.lent

    def _index_usable(self, core, lane: _ToolReadLane) -> bool:
        """Whether the vector index can be used on `lane` now: the process flag, the load flag, and one real KNN
        query with k = 1 (a store without the table, or a query that fails, is only seen by asking)."""
        if not core._VEC_BACKEND_AVAILABLE or core._sqlite_vec is None or lane.vec_failed:
            return False
        probe = struct.pack(f"<{LENT_VECTOR_DIM}f", 1.0, *([0.0] * (LENT_VECTOR_DIM - 1)))
        try:
            lane.lent.execute(
                "SELECT node_id FROM vec_nodes WHERE embedding MATCH ? AND k = 1", (probe,)).fetchall()
        except Exception:  # noqa: BLE001 -- for any reason: the index cannot be used here
            return False
        return True

    def _read_lane_busy(self, name: str, lane: _ToolReadLane) -> dict:
        return {
            "status": "rejected",
            "reason": "read_lane_busy",
            "detail": f"the {lane.name} read lane is busy: {name} waits at most {SURFACE_LOCK_WAIT_S} s for it, "
                      "and nothing was searched",
            "remedy": "retry; the recall of a later prompt asks again",
        }

    def _read_lane_unavailable(self, lane: _ToolReadLane, exc: BaseException) -> dict:
        logging.getLogger("engramd_owner").warning(
            "tool read: the %s lane could not be opened (%s: %s)", lane.name, type(exc).__name__, exc)
        return {
            "status": "rejected",
            "reason": "read_lane_unavailable",
            "detail": f"the {lane.name} read lane could not be opened: {type(exc).__name__}",
            "remedy": "see the owner log; restart the owner",
        }

    def _vector_index_unavailable(self, name: str) -> dict:
        if name in INTERNAL_READ_METHODS:  # no flag governs it
            return {
                "status": "rejected",
                "reason": "vector_index_unavailable",
                "detail": f"the vector index could not be used for this call, and {name} does not search by embedding "
                          "without it in the owner",
                "remedy": "see the owner log",
            }
        return {
            "status": "rejected",
            "reason": "vector_index_unavailable",
            "detail": f"the vector index could not be used for this call, and {name} does not search by embedding "
                      "without it in the owner",
            "remedy": "see the owner log; set engramd.embedding_reads_via_owner to false in config.json to run the "
                      "tool in the server process meanwhile",
        }

    def _note_light_hold(self, name: str, seconds: float) -> None:
        """Count and, at most once an hour per tool, warn about a light body that held its lock too long. The line
        holds the tool's name and the time only."""
        if seconds <= LIGHT_HOLD_MAX_S:
            return
        with self._slow_light_lock:
            self._slow_light_holds[name] = self._slow_light_holds.get(name, 0) + 1
        if self._slow_light_log_limiter.admit(
                name, self._hold_clock(), SLOW_LIGHT_LOG_WINDOW_S, SLOW_LIGHT_LOG_MAX_TOOLS) is not None:
            logging.getLogger("engramd_owner").warning(
                "tool read %s held the light lane for %.2f s (the bound is %s s); measure it again or route it to "
                "the heavy lane", name, seconds, LIGHT_HOLD_MAX_S)

    def _slow_light_report(self) -> dict:
        with self._slow_light_lock:
            return {"slow_light_holds": dict(self._slow_light_holds)} if self._slow_light_holds else {}

    def _missing_pattern_texts(self, tool_reads, lent, payload_json: str, vectors: dict, asked: str) -> list:
        """The texts an `engram_query_pattern` body needs and was not lent, in its order, once each. Raises when the
        pattern's list does not hold `asked`, the text the body stopped at: list and body disagree."""
        listed = tool_reads.pattern_texts(lent, payload_json)
        missing = [text for text in dict.fromkeys(listed) if text not in vectors]
        if asked not in missing:
            raise RuntimeError("the pattern's text list does not hold the text its body asked to embed")
        return missing

    def _run_tool_read_body(self, tool_reads, lane: _ToolReadLane, name: str, args: tuple,
                            execution_deadline: float, lending=None, held=None, covered=frozenset(),
                            must_have_index: bool = False):
        """Run ONE body on `lane`'s connection, under the request deadline; called with `lane.lock` held.
        -> ("ok", <the body's return value>), ("rejected", <a wire rejection dict>), for
        `engram_query_pattern` alone ("needs_vectors", <the texts to lend>), or, on the light lane alone,
        ("heavy", None): no row covers the call in the lane's index state (`covered` = the states a row covers
        it in), nothing ran, run it on the heavy lane. `must_have_index`: refuse the call if this lane's index is not
        usable, on either lane. `lending` is None, or
        (vectors, model, available) to lend the embedder for the call. `held` is None, or a list that takes the
        body's calibration write (`hold_pattern_telemetry`), for the caller to run if it answers. If the deadline stopped ANY statement of the
        body, the reply is the deadline rejection, whatever the body returned or raised (a body may swallow the
        interrupt and answer as if it had found nothing)."""
        core = sys.modules["engram_core"]
        stopping = {
            "status": "rejected",
            "reason": "owner_stopping",
            "detail": "the owner is shutting down; its read path is closed",
            "remedy": "retry once the owner has restarted",
        }
        if lane.closed:
            return "rejected", stopping
        try:
            conn, lent = self._tool_read_connection(core, lane)
        except Exception as exc:  # noqa: BLE001 -- refused by name; never run on the other lane instead
            return "rejected", self._read_lane_unavailable(lane, exc)
        if conn is None:
            return "rejected", stopping
        # Does this call need the vector index? A payload the body refuses does not.
        asks_index = (name == "engram_surface" and tool_reads.surface_asks_semantic(args[0])) \
            or (name == "engram_query" and tool_reads.query_asks_semantic(args[0]))
        needs_index = name == "engram_query_pattern" and tool_reads.pattern_needs_index(args[0])
        refused_before = len(lent.refused_writes)
        stopped: list = []
        rejection = None
        result = None
        needed = None
        elsewhere = False
        usable = True
        loop = None
        _arm_read_deadline(conn, execution_deadline, stopped=stopped)
        try:
            if lane is self._light or asks_index or needs_index:
                usable = self._index_usable(core, lane)
            if (must_have_index or needs_index) and not usable:
                rejection = self._vector_index_unavailable(name)
            elif lane is self._light and ("usable" if usable else "missing") not in covered:
                elsewhere = True
            if rejection is None and not elsewhere:
                with core.lend_connection(lambda: lent), core.forbid_python_vector_loop() as loop, \
                        (contextlib.nullcontext() if lending is None else core.lend_vectors(*lending)), \
                        (contextlib.nullcontext() if held is None else tool_reads.hold_pattern_telemetry(held)):
                    try:
                        if name in INTERNAL_READ_METHODS:
                            result = tool_reads.run_internal_body(
                                name, args,
                                lambda: self._similar_search_window(conn, execution_deadline, stopped),
                                MAX_READ_RESPONSE_BYTES)
                        elif name in EMBEDDING_READ_METHODS:
                            result = tool_reads.run_embedding_body(name, *args)
                        else:
                            result = tool_reads.run_body(name, *args)
                    except core.VectorNotLent as exc:
                        if name != "engram_query_pattern":
                            raise
                        # still on the lent connection and under the armed deadline
                        needed = self._missing_pattern_texts(tool_reads, lent, args[0], lending[0], exc.text)
        except core.LentConnectionError:
            rejection = self._tool_read_write_refused(name, lent.refused_writes[refused_before:])
        except core.SemanticSearchNotRun:
            # a search site with no catch of its own: only the refused Python loop raises here
            rejection = self._vector_index_unavailable(name)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_INTERRUPT", 9) \
                    or str(exc) == "interrupted":
                raise  # `_run_client_read` maps it to the deadline rejection
            rejection = self._tool_read_body_failed(name, exc)
        except Exception as exc:  # noqa: BLE001 -- a body's failure is a typed rejection, never a dropped connection
            rejection = self._tool_read_body_failed(name, exc)
        finally:
            conn.set_progress_handler(None, 0)  # no stale deadline for the next call
        if stopped:
            return "rejected", self._read_deadline_rejection("the read was aborted at the request deadline")
        if rejection is not None:
            return "rejected", rejection
        if elsewhere:
            return "heavy", None
        if len(lent.refused_writes) > refused_before:
            # the body swallowed the refusal and went on: the lender saw it all the same
            return "rejected", self._tool_read_write_refused(name, lent.refused_writes[refused_before:])
        if name == "engram_query_pattern" and loop.refused:
            return "rejected", self._vector_index_unavailable(name)  # never fewer results
        if needed is not None:
            return "needs_vectors", needed
        if name in ("engram_surface", "engram_query") and (loop.refused or (asks_index and not usable)):
            result = _with_index_unavailable(result)
        return "ok", result

    @contextlib.contextmanager
    def _similar_search_window(self, conn, execution_deadline: float, outer_stopped: list):
        """The deadline of the similar search inside an internal read. The runner turns ANY
        entry of its `stopped` list into a refusal of the whole read, and a connection has one progress handler, so the
        search gets a handler of its own with a list of its own, and the request's handler and list are put back on
        the way out, also after an exception. Yields that list, or None when the moment is already past (nothing is
        searched then)."""
        until = min(time.monotonic() + SIMILAR_SEARCH_DEADLINE_S, execution_deadline - SIMILAR_SEARCH_MARGIN_S)
        if until <= time.monotonic():
            yield None
            return
        own: list = []
        _arm_read_deadline(conn, until, stopped=own)
        try:
            yield own
        finally:
            _arm_read_deadline(conn, execution_deadline, stopped=outer_stopped)

    def _handle_tool_read(self, name: str, params: dict, deadline: float) -> dict:
        """One of the tool-read methods (#5297, S-3a of #2652; #5438, S-3b): the tool's BARE body, moved byte for byte to
        `engram_tool_reads`, run on this owner's dedicated read connection through the connection seam
        (`engram_core.lend_connection`) with a read `LentConnection` over it.

        Wire: params = {"payload_json": <the tool's raw string argument>} for the tools that take one (engram_stats,
        engram_list) and {} for the two that take none
        (engram_list_focused, engram_focus_sets); anything else is a named `invalid_params` and nothing
        runs. The RAW string, not a parsed dict, so the body's own error replies are byte-equal on both paths. Reply `ok`
        carries `result` = the body's return string; `engram_query_pattern` may instead reply `needs_vectors` with
        `texts`, under the same byte limit. The tools in EMBEDDING_READ_METHODS also take `vectors`
        (`_decode_lent_vectors`: `invalid_vectors` / `model_mismatch`, before any lock or search), which are lent to the
        embedder for the call.

        Order: (1) validate; (2) the read path must be open (`owner_stopping`); (3) the lazy runtime import, after
        validation and BEFORE the lock (a cold import must not hold it); (4) the choice of lane (#5297): `light` only
        for a call a row of MEASURED_LIGHT can cover, or a recall that must have the index; else `heavy`. `light` is
        asked first, and the index of the lane the call runs on is checked too; (5) the shared lock / deadline / error
        tail (`_run_client_read`, on the lane's lock; engram_surface waits at most SURFACE_LOCK_WAIT_S in all, then
        `read_lane_busy`); (6) the answer must be a string within MAX_READ_RESPONSE_BYTES.
        A body that raises is `tool_read_body_failed` (the exception TYPE and a fixed message on the wire, the detail in
        the log); a write attempt, swallowed or not, is `tool_read_write_refused`. Not in NO_STORE_METHODS, so the
        displacement self-check in `_dispatch` guards it.

        The methods of INTERNAL_READ_METHODS (#5473) come through here too and are not tools: their own params are
        validated first (`_internal_read_param_refusal`, by name, then the `vectors` block and its one-text rule), they
        always run on `heavy`, with no index required, and their body gets a window for the deadline of its own search.

        `tool_timing` stays server-side: the wrapper in `server` times the whole call, this hop included.
        The owner has no
        embedding model: the four pure-read bodies never reach the embedder (a cell traps it), and the embedding bodies
        reach only the vectors lent to them."""
        internal = name in INTERNAL_READ_METHODS  # #5473: an owner read that is not a tool; params are its own
        embeds = internal or name in EMBEDDING_READ_METHODS
        refusal = (_internal_read_param_refusal(name, params) if internal
                   else _embedding_read_param_refusal(name, params) if embeds
                   else _tool_read_param_refusal(name, TOOL_READ_METHODS[name], params))
        if refusal is not None:
            return refusal
        if self._client_read_gate is None or self._light.closed or self._heavy.closed:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }
        try:
            tool_reads = _engram_tool_reads(self.engram_home)
        except ImportError as exc:
            return self._tool_read_runtime_unavailable(exc)
        args = (tuple(params[key] for key in INTERNAL_READ_ARGS[name]) if internal
                else (params["payload_json"],) if TOOL_READ_METHODS[name] else ())
        lending = None
        if embeds:
            core = sys.modules["engram_core"]
            model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
            refusal, vectors, available = _decode_lent_vectors(params.get("vectors"), model)
            if refusal is None and internal and list(vectors) != ([params["claim"]] if available else []):
                # One text only, and it is the claim: nobody can search one text by keyword and another by vector.
                refusal = _invalid_vectors("the vectors block must hold the claim as its one text, and no text when "
                                           "available is false")
            if refusal is not None:
                return refusal
            lending = (vectors, model, available)

        held = [] if name == "engram_query_pattern" else None
        payload_json = args[0] if args and not internal else None
        covered = _covered_states(tool_reads, name, payload_json)
        # Recall is refused without the index only if its search would reach it: semantic search asked, an embedder
        # that is there (`available`), and no `missing` row to answer by keywords. Such a recall asks `light` first,
        # and the index of the lane it then runs on is checked too.
        must_have_index = (
            name == "engram_surface" and lending[2]
            and not any(row.index == "missing" for row in _rows_for(name))
            and tool_reads.surface_asks_semantic(payload_json))
        on_light = bool(covered) or must_have_index
        wait_ends = time.monotonic() + SURFACE_LOCK_WAIT_S

        def run_on(lane: _ToolReadLane):
            def run(execution_deadline: float):
                return self._run_tool_read_body(
                    tool_reads, lane, name, args, execution_deadline, lending, held, covered, must_have_index)

            bounded = {}
            if name == "engram_surface":
                bounded = {"max_wait": max(0.0, wait_ends - time.monotonic()) if lane is self._heavy and on_light
                           else SURFACE_LOCK_WAIT_S, "busy": self._read_lane_busy(name, lane)}
            held_s: list = []
            failure, outcome = self._run_client_read(
                deadline, run, family="tool_read", lock=lane.lock, record_lockwait=False,
                on_held=held_s.append if lane is self._light else None, **bounded)
            if held_s and (outcome is None or outcome[0] != "heavy"):
                self._note_light_hold(name, held_s[0])
            return failure, outcome

        try:
            failure, outcome = run_on(self._light if on_light else self._heavy)
            if failure is None and outcome[0] == "heavy":
                failure, outcome = run_on(self._heavy)
        except ImportError as exc:  # the runtime vanished between the import above and the body
            return self._tool_read_runtime_unavailable(exc)
        if failure is not None:
            return failure
        kind, outcome = outcome
        if kind == "rejected":
            return outcome  # a rejection built above
        if kind == "needs_vectors":
            reply = {"status": "needs_vectors", "texts": outcome}
            wire_bytes = len(json.dumps(reply).encode("utf-8"))
            return self._tool_read_too_large(wire_bytes) if wire_bytes > MAX_READ_RESPONSE_BYTES else reply
        if not isinstance(outcome, str):
            logging.getLogger("engramd_owner").warning(
                "tool read %s: the body returned a %s, not a string; refusing, not coercing", name, type(outcome).__name__)
            return _df_rejection(
                "tool_read_result_malformed", f"{name} returned a {type(outcome).__name__}, not a string",
                "this is a defect in the tool body; see the owner log")
        wire_bytes = len(outcome.encode("utf-8", "surrogatepass"))
        if wire_bytes > MAX_READ_RESPONSE_BYTES:
            return self._tool_read_too_large(wire_bytes)
        for write in held or ():
            write()  # the calibration line of an answered call
        return {"status": "ok", "result": outcome}

    def _tool_read_too_large(self, wire_bytes: int) -> dict:
        return {
            "status": "rejected",
            "reason": "result_too_large",
            "detail": f"the result is {wire_bytes} bytes; the maximum is {MAX_READ_RESPONSE_BYTES}; nothing was sent",
            "remedy": "narrow the request (a smaller limit or filter); do NOT restart the owner, the answer cannot be served through it as asked",
        }

    def _retire_tool_read_conn(self, park: bool) -> None:
        """Shutdown of the tool-read connections (#5297): both lanes, within ONE budget of TOOL_READ_CLOSE_WAIT_S;
        the second lane gets what the first left, never less than 0."""
        wait_ends = time.monotonic() + TOOL_READ_CLOSE_WAIT_S
        for lane in (self._light, self._heavy):
            self._retire_lane(lane, park, max(0.0, wait_ends - time.monotonic()))

    def _retire_lane(self, lane: _ToolReadLane, park: bool, wait_s: float) -> None:
        """The one place a lane's connection is closed or parked. Takes `lane.lock` (waiting at most `wait_s`) so a
        body is never closed under; sets `lane.closed` first, under it, so no later request opens a connection
        nothing would close. `park`: the displaced-substrate case, and a stuck publish build when `_cleanup` could not
        get `_owner_lock` in time (whoever held it), where a connection must NOT be closed (a clean close of a stale holder checkpoints an orphan
        WAL over newer data): it goes into `_DISPLACED_CONNECTIONS_KEEPALIVE`, as the other two do. A body still
        running after the wait parks it too."""
        got = lane.lock.acquire(timeout=wait_s)
        try:
            lane.closed = True
            conn, lane.conn, lane.lent = lane.conn, None, None
        finally:
            if got:
                lane.lock.release()
        if conn is None:
            return
        if park or not got:
            _DISPLACED_CONNECTIONS_KEEPALIVE.append(conn)
            return
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _handle_df(self, params: dict, deadline: float) -> dict:
        """The typed `df` method (U6b, #3665): document frequencies for a list of
        terms from `nodes_fts_vocab`. Wire: params = {"terms": [<str>, ...]}
        (1..DF_TERMS_MAX, no other key; each violation has its own named
        reason, see `_df_param_refusal`); reply `ok` carries `result` = rows
        `[term, doc]` for each term PRESENT in the vocabulary (absent terms
        contribute no row; row order is not part of the contract).

        Order: (1) validate -- nothing is prepared on the store connection for a
        refused request; (2) only then touch `self._client_read_gate`, the same
        client-read-only route as `read` (never `_owner_conn` / `_owner_lock`);
        (3) the vocab table must be the `row` fts5vocab variant; (4) run the
        fixed DF_SQL with the terms bound as ONE JSON-list parameter."""
        refusal = _df_param_refusal(params)
        if refusal is not None:
            return refusal
        terms = params["terms"]
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }

        def run(execution_deadline: float):
            ddl = gate.execute_typed(DF_VOCAB_DDL_SQL, (), deadline=execution_deadline)
            if not ddl:
                # Never created here: the client-read authorizer denies CREATE,
                # and the owner does not build the vocab table on a read path.
                return {
                    "status": "rejected",
                    "reason": "vocab_table_absent",
                    "detail": "nodes_fts_vocab is not in this store's sqlite_master",
                    "remedy": "the vocab table is created by the IDF writer path (engram_idf.ensure_vocab_table); the owner-connection shim treats every term as absent from the vocabulary and returns no rows, so IDF scoring yields no keywords until it exists",
                }
            match = _DF_VOCAB_VARIANT_RE.search(_DF_SQL_COMMENT_RE.sub(" ", ddl[0][0] or ""))
            if match is None or match.group(1).lower() != "row":
                return {
                    "status": "rejected",
                    "reason": "unsupported_vocab_variant",
                    "detail": "nodes_fts_vocab is not an fts5vocab(..., 'row') table; df needs the row shape (term, doc, cnt)",
                    "remedy": "the col and instance variants return different column shapes and row semantics; recreate the vocab table as the row variant",
                }
            return gate.execute_typed(DF_SQL, (json.dumps(terms),), deadline=execution_deadline)

        failure, outcome = self._run_client_read(deadline, run, family="df")
        if failure is not None:
            return failure
        if isinstance(outcome, dict):
            return outcome
        reply, _counted = _render_read_rows(outcome)
        return reply

    def _handle_chain(self, params: dict, deadline: float) -> dict:
        """The typed `chain` method (#3740 Cut A): the generalization chain of one node as
        ONE request, instead of a hop-by-hop walk of 12-14 round trips. Wire: params =
        {"node_id": <str>, "max_depth": <int>} (exactly these keys; each violation has its
        own named reason, see `_chain_param_refusal`); reply `ok` carries `result` = the dict
        `engram_core.generalization_chain` returned, JSON round-tripped (keys are strings).
        A `max_depth` above CHAIN_MAX_DEPTH_CAP is CLAMPED to it, not rejected.

        This runs engram_core's OWN function on the client-read connection; it does not
        re-implement the walk, so the owner and direct paths are equal by construction.
        The client sends no SQL: `node_id` is bound as a parameter of statements fixed in
        engram_core, and `_TYPED_STATEMENTS` is not widened (see `_ClientReadGate.run_chain`).

        Order: (1) validate -- nothing is prepared on the store connection for a refused
        request; (2) only then touch `self._client_read_gate`, the same client-read-only
        route as `read` / `df` (never `_owner_conn` / `_owner_lock`), through the shared
        lock / deadline / error tail; (3) bound the serialised reply by
        CHAIN_RESULT_MAX_BYTES -- `claim` is unbounded by design, so an oversized chain is a
        named `chain_result_too_large`, never a truncated chain. A store without the tables
        the walk reads is a named `read_failed`, as for any SQLite error; an owner whose
        runtime lacks engram_core answers `chain_runtime_unavailable`."""
        refusal = _chain_param_refusal(params)
        if refusal is not None:
            return refusal
        node_id = params["node_id"]
        depth = min(params["max_depth"], CHAIN_MAX_DEPTH_CAP)
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }

        # Import engram_core HERE: after validation, before `_client_read_lock`. A cold import
        # (tens of ms) must not hold the lock that `read` / `df` wait on, nor eat the walk's
        # deadline; a failed import acquires nothing. `run_chain` calls the accessor again,
        # which is then a `sys.modules` hit.
        try:
            _engram_core(self.engram_home)
        except ImportError as exc:
            return self._chain_runtime_unavailable(exc)

        def run(execution_deadline: float):
            return gate.run_chain(node_id, depth, deadline=execution_deadline)

        try:
            failure, outcome = self._run_client_read(deadline, run, family="chain")
        except ImportError as exc:  # engram_core vanished between the import above and the walk
            return self._chain_runtime_unavailable(exc)
        if failure is not None:
            return failure
        # Serialise once: the bound is counted on, and the reply sent as, the SAME text.
        result_text = json.dumps(outcome)
        wire_text = '{"status": "ok", "result": ' + result_text + "}"
        if len(wire_text) > CHAIN_RESULT_MAX_BYTES:
            return {
                "status": "rejected",
                "reason": "chain_result_too_large",
                "detail": f"the chain is {len(wire_text)} bytes serialised; the maximum is {CHAIN_RESULT_MAX_BYTES}; nothing was sent",
                "remedy": "this is a property of the data (an unbounded `claim` on a head), not an outage -- do NOT restart the owner; the chain cannot be served through the owner",
            }
        return _RenderedReadOk(outcome, wire_text)

    @staticmethod
    def _chain_runtime_unavailable(exc: Exception) -> dict:
        logging.getLogger("engramd_owner").warning("chain: engram_core could not be imported: %s", exc)
        return {
            "status": "rejected",
            "reason": "chain_runtime_unavailable",
            "detail": f"the owner could not import engram_core: {type(exc).__name__}",
            "remedy": "the owner's runtime is incomplete (engram_core.py must sit beside engramd_owner.py); reinstall the plugin and restart the owner",
        }

    def _handle_confidence_by_type(self, params: dict, deadline: float) -> dict:
        """The typed `confidence_by_type` method (#3741): the by_type confidence distribution for
        up to CBT_MAX_MODES windows as ONE request, for the session-start calibration block.
        Wire: params = {"modes": [<str>, ...]} (exactly that key; each violation has its own
        named reason, see `_cbt_param_refusal`; an over-long list is refused, never clamped,
        section 3.6); reply `ok` carries `result` = {"current_turn": int, "by_mode": {mode:
        {"by_type": {type: {n, mean, p25, p50, p75, p90, p95}}}}}.

        Runs engram_stats' OWN `confidence_by_type` on the client-read connection (see
        `_ClientReadGate.run_confidence_by_type`); it is read-only -- no write, no tool_timing, no
        migration.

        Order (as `chain`): (1) validate -- nothing is prepared for a refused request; (2) the
        lazy runtime import, after validation and BEFORE `_client_read_lock` (a cold import must
        not hold the lock `read` / `df` wait on; a failed import acquires nothing) -- an owner
        whose runtime lacks the modules answers `cbt_runtime_unavailable`; (3) the shared
        lock / deadline / error tail."""
        refusal = _cbt_param_refusal(params)
        if refusal is not None:
            return refusal
        modes = list(params["modes"])
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }
        try:
            _engram_core(self.engram_home)
            import engram_stats  # noqa: F401 -- warm the import outside the lock
        except ImportError as exc:
            return self._cbt_runtime_unavailable(exc)

        def run(execution_deadline: float):
            return gate.run_confidence_by_type(modes, deadline=execution_deadline)

        try:
            failure, outcome = self._run_client_read(deadline, run, family="confidence_by_type")
        except ImportError as exc:  # the runtime vanished between the import above and the read
            return self._cbt_runtime_unavailable(exc)
        if failure is not None:
            return failure
        return {"status": "ok", "result": outcome}

    def _handle_user_version(self, params: dict, deadline: float) -> dict:
        """The typed `user_version` method (#2652 row 43): the store's `PRAGMA user_version`, for the
        health exam's schema-version check. Wire: params = {} (no key at all: any key is refused by name,
        `invalid_params`); reply `ok` carries `result` = {"user_version": <int>}, exactly that one key.

        Not a `ping` field (`ping` is the one NO_STORE_METHODS member, exempt from the displacement
        self-check) and not a read template (`PRAGMA user_version` is not a SELECT): this method is
        guarded by the displacement self-check in `_dispatch` like every method outside NO_STORE_METHODS.

        Order (as `confidence_by_type`): (1) validate -- nothing is read for a refused request; (2) the
        client-read gate must exist (`owner_stopping`); (3) the shared lock / deadline / error tail,
        running ONE PRAGMA on the client-read connection (`_ClientReadGate.run_user_version`). A result
        that is not an int (a bool is not an int here) is an error answer, never coerced."""
        if not isinstance(params, dict) or params:
            keys = sorted(map(str, params)) if isinstance(params, dict) else ["<params>"]
            return _df_rejection(
                "invalid_params",
                "user_version takes no parameters; got: " + ", ".join(keys),
                "send an empty params object",
            )
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }

        def run(execution_deadline: float):
            return gate.run_user_version(deadline=execution_deadline)

        failure, outcome = self._run_client_read(deadline, run, family="user_version")
        if failure is not None:
            return failure
        if isinstance(outcome, bool) or not isinstance(outcome, int):
            logging.getLogger("engramd_owner").warning(
                "user_version: the store answered a non-integer (%s); refusing, not coercing", type(outcome).__name__)
            return _df_rejection(
                "user_version_not_int",
                f"PRAGMA user_version answered a {type(outcome).__name__}, not an integer",
                "the store is damaged or the owner is defective; see the owner log",
            )
        return {"status": "ok", "result": {"user_version": outcome}}

    def _handle_store_class(self, params: dict, deadline: float) -> dict:
        """The typed `store_class` method (#5098, ledger row 84): the two facts `engram_core._refuse_config_missing`
        classifies a store by when config.json is absent. Wire: params = {} (no key at all: any key is refused by
        name, `invalid_params`); reply `ok` carries `result` = {"nodes_table": <bool>, "axiom_count": <int>}, exactly
        those two keys.

        Same order and guards as `user_version`: (1) validate -- nothing is read for a refused request; (2) the
        client-read gate must exist (`owner_stopping`); (3) the shared lock / deadline / error tail, running the two
        fixed reads on the client-read connection (`_ClientReadGate.run_store_class`). It is not in
        NO_STORE_METHODS, so the displacement self-check in `_dispatch` guards it. A result that is not exactly
        {bool, non-negative int (a bool is not an int here)} is an error answer, never coerced."""
        if not isinstance(params, dict) or params:
            keys = sorted(map(str, params)) if isinstance(params, dict) else ["<params>"]
            return _df_rejection(
                "invalid_params",
                "store_class takes no parameters; got: " + ", ".join(keys),
                "send an empty params object",
            )
        gate = self._client_read_gate
        if gate is None:
            return {
                "status": "rejected",
                "reason": "owner_stopping",
                "detail": "the owner is shutting down; its read path is closed",
                "remedy": "retry once the owner has restarted",
            }

        def run(execution_deadline: float):
            return gate.run_store_class(deadline=execution_deadline)

        failure, outcome = self._run_client_read(deadline, run, family="store_class")
        if failure is not None:
            return failure
        if (not isinstance(outcome, dict) or sorted(outcome) != ["axiom_count", "nodes_table"]
                or not isinstance(outcome["nodes_table"], bool)
                or isinstance(outcome["axiom_count"], bool) or not isinstance(outcome["axiom_count"], int)
                or outcome["axiom_count"] < 0):
            logging.getLogger("engramd_owner").warning(
                "store_class: the store answered a malformed classification (%s); refusing, not coercing",
                type(outcome).__name__)
            return _df_rejection(
                "store_class_malformed",
                f"the store_class read answered {type(outcome).__name__}, not {{nodes_table: bool, axiom_count: int}}",
                "the store is damaged or the owner is defective; see the owner log",
            )
        return {"status": "ok", "result": {"nodes_table": outcome["nodes_table"], "axiom_count": outcome["axiom_count"]}}

    @staticmethod
    def _cbt_runtime_unavailable(exc: Exception) -> dict:
        logging.getLogger("engramd_owner").warning("confidence_by_type: runtime could not be imported: %s", exc)
        return {
            "status": "rejected",
            "reason": "cbt_runtime_unavailable",
            "detail": f"the owner could not import its stats runtime: {type(exc).__name__}",
            "remedy": "the owner's runtime is incomplete (engram_core.py and engram_stats.py must sit beside engramd_owner.py); reinstall the plugin and restart the owner",
        }

    def _read_failed(self, exc: Exception) -> dict:
        logging.getLogger("engramd_owner").warning(
            "client read failed: %s: %s", type(exc).__name__, exc)
        return {
            "status": "rejected",
            "reason": "read_failed",
            "detail": f"{type(exc).__name__}: {exc}"[:200],
            "remedy": "the statement was admitted but could not complete (an over-limit value, a locked or damaged store); see the owner log",
        }

    def _handle_snapshot(self, params: dict, deadline: float) -> dict:
        """Contract item 5: writes a quiesced, consistent copy of the
        store to a caller-named destination path, using SQLite's backup
        API (sqlite3.Connection.backup(), stdlib) FROM the owner-internal
        connection (`_owner_conn` -- docs/internal/2652-security-slice-design.md
        SS3.1: snapshot() runs on the owner-internal path, never the
        client-read one). A client-facing service, not a manager
        mechanism -- no domain-engine machinery here, just a direct
        sqlite3 operation.

        Param shape: {"dest_path": "<path>"} -- the caller names an
        absolute destination path. If the destination's parent directory
        doesn't exist or isn't writable, this REJECTS cleanly rather than
        silently creating it -- a deliberate, conservative choice (see the
        fairy handoff's design-choices section): creating directories on
        the caller's behalf can mask a caller bug (e.g. a typo'd path) and
        is a more surprising default than a clear rejection naming exactly
        what's wrong.

        `deadline` (round 2, #3194, Borges's ruling on issue #3194's
        comment thread): the caller's (possibly snapshot-extended)
        end-to-end REQUEST deadline, anchored to accept-time. This method
        derives its own EXECUTION deadline from it (round 6, below) and
        uses only that for execution. The backup
        itself is STEPPED (`pages=SNAPSHOT_BACKUP_STEP_PAGES`) with a
        `progress` callback that raises `_SnapshotDeadlineExceeded` once
        `time.monotonic()` passes the execution deadline -- `backup()` propagates that
        raise cleanly out (measured; see `_SnapshotDeadlineExceeded`'s own
        docstring), so the abort surfaces here as a normal Python
        exception, not a special sqlite3 error code. The
        `with self._owner_lock:` block's own `__exit__` is what releases
        the lock on abort (no second, hand-rolled release path to get
        wrong).

        STAGE-THEN-ATOMIC-REPLACE, never write straight to `dest_path`
        (#3194, Mira's third security finding on #3201's 18cd14b2, Borges's
        designer ruling on the same issue thread): the ORIGINAL round-2
        code backed up directly INTO `dest_path` and, on a deadline abort,
        unconditionally `unlink()`'d it -- Mira's exact-head reproduction
        (an existing sentinel `.db` at the destination) showed this
        DESTROYS a caller's pre-existing file, not just a partial output
        this call created. Fixed: the backup target is a private,
        `O_EXCL`-created temp file in the SAME directory as `dest_path`
        (`tempfile.mkstemp`, so this call is guaranteed to own it, and
        same-directory is what makes the final `os.replace()` atomic --
        `os.replace` across filesystems is NOT atomic). On SUCCESS, the
        temp file is `fsync`'d then `os.replace()`'d onto `dest_path` --
        one atomic rename, so a reader of `dest_path` (viz, health
        snapshots, the sleep backup, per Borges's ruling) never observes a
        torn/partial file, and the previous file at `dest_path` (if any)
        is atomically superseded in one step, not unlinked-then-recreated.
        On ANY failure (deadline abort, or a `sqlite3.Error` mid-backup),
        ONLY the temp file is removed; `dest_path` -- whether it existed
        before this call or not -- is NEVER touched. A `{"status":
        "rejected", "reason": "deadline_exceeded", ...}` wire dict is
        still returned on abort, and (round 6, below) it now reaches the
        wire: it is composed with `SNAPSHOT_RESPONSE_RESERVE` still in
        hand, so `_handle_connection()`'s post-dispatch send gate lets it
        through.

        BOUNDED FINALIZE WORKER, CAPACITY, AND COMMIT-STATE PROTOCOL (#3194
        round 5, Borges's REVISED and FINAL protocol -- his first ruling on
        Mira's fsync/deadline findings (round 4, on #3201's pushed head
        71de4d80) was superseded TWICE, in-thread, after Mira found a real
        gap in it: moving `fsync`/`os.replace` off `_owner_lock` bounds
        *other* clients, but gave no finite bound on *the request itself*
        -- the request thread and its temp file were held for as long as
        the disk took, and concurrent slow fsyncs could accumulate without
        limit. This is the corrected, final protocol, replacing round 4's
        store-lock-only fix above):

        The store lock covers only the backup into the temp file.
        Durability (`fsync`) and the atomic swap (`os.replace`) run on a
        bounded finalize worker: the request waits on it only until the
        deadline, and at most `SNAPSHOT_FINALIZE_SLOTS` finalizes may be
        outstanding, with a call that finds none free refused at once.
        `os.replace` is issued only while the call is neither abandoned nor
        past its deadline, and temp cleanup is owned by a single `finally`.
        Three residuals are outside any in-process owner's control and are
        stated as exceptions: a pre-deadline commit reservation whose
        rename may be both issued and completed after the deadline (the
        worker can be descheduled between reserving and the syscall;
        reported `commit: indeterminate`, never success; the destination
        is atomically old or new); a hung `fsync` or `os.replace` holds one
        slot and one temp until the kernel returns (bounded in count, not
        time); and process death mid-finalize orphans a temp file beside
        the destination.

        Mechanism, stated precisely: `self._finalize_slots` (a
        `threading.BoundedSemaphore(SNAPSHOT_FINALIZE_SLOTS)`, one per
        owner, shared across every snapshot() call) is acquired
        non-blocking BEFORE the backup begins -- see the capacity-gate
        check below, right after param validation. If no slot is free,
        this method returns `{"status": "rejected", "reason": "busy", ...}`
        immediately, before the store lock is ever taken or a temp file
        ever created (test (e), tests/test_engramd_owner.py). If a slot IS
        acquired, this thread does the backup-into-temp step exactly as
        before (unchanged: still under `_owner_lock`, still deadline-
        checked via the `progress` callback, still bounded to the
        execution deadline + one backup step) -- and releases the slot itself if that phase
        aborts or fails, since no worker exists yet to inherit it.

        Once the backup succeeds, a `_FinalizeOutcome` (a small,
        lock-guarded `pending -> committing -> committed`/`aborted` state
        machine -- see its own class docstring) is created for this call,
        and `_finalize_worker()` is spawned on its own `threading.Thread`
        to run `fsync` then `os.replace` -- the WORKER, not the request
        thread, now owns the finalize slot and releases it in its own
        `finally` when it exits, whatever the outcome. The REQUEST thread
        waits on `outcome.event` (a `threading.Event`, set exactly once by
        the worker on every exit path) with `timeout =
        execution_deadline - time.monotonic()` -- NOT a bare `.join()` on
        the worker thread, which would defeat the whole point: the response
        time is bounded by the deadline no matter how slow the disk is
        (test (d)).

        If the wait times out (the worker hasn't finished by the
        deadline), the request thread takes `outcome.lock` and, ONLY if
        the state is still `"pending"` (the worker hasn't reached its own
        commit-gate check yet), sets it to `"abandoned"` and returns
        `deadline_exceeded` at once -- the destination is GUARANTEED
        untouched, because the worker checks for `"abandoned"` under the
        same lock before it ever issues `os.replace` (test (f)). If, by
        the time the request thread takes the lock, the worker has already
        moved past `"pending"` into `"committing"` (a commit was RESERVED
        before the deadline; the rename may be issued and completed after
        it -- Borges's precise R1 wording), the response is
        `deadline_exceeded` with an ADDITIONAL top-level `"commit":
        "indeterminate"` key -- a deliberate design choice (see the fairy
        handoff's ambiguous-decision log) to make the two shapes
        distinguishable: "never touched" carries no `commit` key at all;
        "maybe touched" always does (test (g)).

        SPLIT DEADLINE AND CLIENT CONTRACT (#3194 round 6, Borges's ruling
        on the round-5 finding that the send gate dropped every
        timeout-driven response). The one end-to-end deadline covers
        frame acquisition, execution AND response delivery, so a response
        composed AT the request deadline has spent the whole budget on
        execution and left none for delivery. `execution_deadline =
        deadline - SNAPSHOT_RESPONSE_RESERVE` (a named module constant,
        read at call time; see its comment for the measurement). EVERY
        execution-side use takes the execution deadline, never the request
        deadline: (a) the `backup()` progress check, (b) the request
        thread's wait on the finalize worker, (c) the worker's
        abandon-or-commit gate. The request thread therefore composes its
        `deadline_exceeded` / `commit: "indeterminate"` response with the
        reserve still in hand. Response delivery gets the reserve; the send
        gate in `_handle_connection()` still compares against the REQUEST
        deadline and is unchanged -- it is the design's guard against
        delivering after the promise expired.

        Degenerate configuration: if `deadline - SNAPSHOT_RESPONSE_RESERVE`
        is already <= now when the call starts (a tiny test deadline, or a
        deadline smaller than the reserve), the call returns a bounded
        `rejected` / `deadline_exceeded` at once -- no slot taken, no
        backup started, no temp file, `dest` untouched -- and never raises.

        CLIENT CONTRACT for `snapshot()`: an `Unavailable` (a dropped
        connection) must be read as INDETERMINATE. The reserve makes a
        missed delivery rare, not impossible (scheduler stalls). The
        destination is atomically either the old file or the complete new
        snapshot (R1's guarantee), so R1's client-visible form is
        `commit: "indeterminate"` OR `Unavailable`. Both mean "go look at
        dest"; neither ever means success.
        """
        dest_path = params.get("dest_path")
        if not dest_path or not isinstance(dest_path, str):
            return {
                "status": "rejected",
                "reason": "invalid_params",
                "detail": "params.dest_path is required and must be a non-empty string",
                "remedy": 'call snapshot with params={"dest_path": "<absolute path>"}',
            }
        dest = Path(dest_path)
        parent = dest.parent
        if not parent.is_dir():
            return {
                "status": "rejected",
                "reason": "invalid_destination",
                "detail": f"destination parent directory does not exist: {parent}",
                "remedy": (
                    "create the parent directory first, or pass a dest_path "
                    "whose parent directory already exists"
                ),
            }
        # PREMISE (#3240 item 3): os.access() here tests the OWNER's rights,
        # which equals the CALLER's rights only because the peer-credential
        # gate (_check_peer_credentials) admits solely callers whose uid is
        # the owner's. Admitting any cross-uid caller requires replacing
        # this with a check against the CALLER's rights. Pinned by
        # tests/test_engramd_owner_displacement_3240.py::
        # test_snapshot_dest_rights_premise_peer_uid_equals_owner.
        if not os.access(parent, os.W_OK):
            return {
                "status": "rejected",
                "reason": "invalid_destination",
                "detail": f"destination parent directory is not writable: {parent}",
                "remedy": "choose a destination whose parent directory is writable",
            }

        # #3194 round 6 (Borges): the request deadline is SPLIT. Everything
        # below that is EXECUTION-side (the backup progress check, the
        # request thread's wait on the finalize worker, the worker's
        # abandon-or-commit gate) takes `execution_deadline`, never
        # `deadline`; the last `SNAPSHOT_RESPONSE_RESERVE` seconds before
        # the request deadline are left for composing and sending the
        # response. The constant is read HERE, at call time (not captured
        # at import or in __init__), so a test can monkeypatch it.
        execution_deadline = deadline - SNAPSHOT_RESPONSE_RESERVE
        if time.monotonic() >= execution_deadline:
            # Degenerate budget: the execution deadline has already passed
            # (a tiny test deadline, or a request deadline smaller than the
            # reserve). Return a bounded rejection now -- no slot taken, no
            # backup started, no temp file, `dest` untouched.
            return {
                "status": "rejected",
                "reason": "deadline_exceeded",
                "detail": (
                    "snapshot() had no execution time left inside its request "
                    "deadline (after reserving time to deliver the response)"
                ),
                "remedy": (
                    "retry snapshot() with a larger budget; if the configured "
                    "snapshot request deadline is smaller than "
                    "SNAPSHOT_RESPONSE_RESERVE, raise it"
                ),
            }

        # #3194 round 5, Borges's revised ruling, point 3: take a finalize
        # slot non-blocking BEFORE any work begins -- if none is free,
        # refuse `busy` at once and do no work at all (no lock, no backup,
        # no temp file). This thread owns the slot until it either hands
        # it off to a spawned finalize worker (on backup success, below)
        # or releases it itself (on any abort/failure before that handoff
        # -- see the `finally` at the end of this method).
        if not self._finalize_slots.acquire(blocking=False):
            return {
                "status": "rejected",
                "reason": "busy",
                "detail": (
                    f"no finalize slot free (SNAPSHOT_FINALIZE_SLOTS="
                    f"{SNAPSHOT_FINALIZE_SLOTS}); at capacity"
                ),
                "remedy": "retry snapshot() shortly, once an in-flight finalize completes",
            }
        slot_owned_here = True
        try:
            # #3194, Borges's ruling on Mira's third finding: stage into a
            # private O_EXCL temp file in the SAME directory as `dest`
            # (same-directory is what makes the later os.replace() atomic
            # -- a cross-filesystem os.replace() is NOT atomic), never
            # write straight to `dest`. `tempfile.mkstemp` creates it
            # O_EXCL under the hood, so this call is guaranteed to own it
            # regardless of what may or may not already sit at `dest`.
            temp_fd, temp_path_str = tempfile.mkstemp(
                dir=str(parent), prefix=f".{dest.name}.", suffix=".snapshot-tmp"
            )
            temp_path = Path(temp_path_str)
            os.close(temp_fd)  # sqlite3.connect() below opens its own handle to this path

            def _cleanup_temp() -> None:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass

            with self._owner_lock:
                if self._owner_conn is None:  # #5579: the cleanup ran while this waited for the lock
                    _cleanup_temp()
                    return _df_rejection("owner_stopping", "the owner is shutting down; its read path is closed",
                                         "retry once the owner has restarted")
                try:
                    dest_conn = sqlite3.connect(str(temp_path))
                    aborted = False
                    try:
                        def _abort_if_past_deadline(status, remaining_pages, total_pages) -> None:
                            # `sqlite3.Connection.backup()`'s `progress`
                            # callback shape: (status, remaining, pages) --
                            # `status` and the page counts are unused here;
                            # this is purely a deadline check, run between
                            # steps (see SNAPSHOT_BACKUP_STEP_PAGES's own
                            # comment for the step size).
                            if time.monotonic() >= execution_deadline:
                                raise _SnapshotDeadlineExceeded(
                                    "snapshot() exceeded its execution deadline mid-backup"
                                )

                        try:
                            self._owner_conn.backup(
                                dest_conn,
                                pages=SNAPSHOT_BACKUP_STEP_PAGES,
                                progress=_abort_if_past_deadline,
                                sleep=0,
                            )
                        except _SnapshotDeadlineExceeded:
                            aborted = True
                    finally:
                        dest_conn.close()
                    if aborted:
                        # Only the TEMP file is removed -- `dest` (whether
                        # it existed before this call or not) is never
                        # touched (Borges's #3194 amended-contract ruling,
                        # point 3: "leaves no destination file" applies to
                        # the temp staging file this call created, never
                        # to the caller's own path). This abort happens
                        # BEFORE any finalize worker is spawned, so this
                        # thread still owns the slot -- the outer
                        # `finally` below releases it.
                        _cleanup_temp()
                        return {
                            "status": "rejected",
                            "reason": "deadline_exceeded",
                            "detail": "snapshot() did not complete within its request deadline",
                            "remedy": (
                                "retry snapshot(); if it persists, the store may be too "
                                "large for the current snapshot request deadline"
                            ),
                        }
                except sqlite3.Error as exc:
                    _cleanup_temp()
                    return {
                        "status": "rejected",
                        "reason": "snapshot_failed",
                        "detail": str(exc),
                        "remedy": (
                            "retry snapshot(); if it persists, check disk space "
                            "and destination permissions"
                        ),
                    }

            # Success: `_owner_lock` is released above -- the temp file is
            # a complete, self-contained snapshot the moment backup()
            # returns, and never touches `_owner_conn` again, so nothing
            # past this point needs `_owner_lock` (#3194 round 4's own
            # finding, still true under round 5). Durability (`fsync`) and
            # the atomic swap (`os.replace`) now run on a bounded finalize
            # WORKER thread rather than inline here (#3194 round 5,
            # Borges's revised ruling -- see this method's own docstring
            # for the full protocol and why round 4's inline version left
            # the request itself unbounded). This thread hands the
            # finalize slot OFF to the worker here (`slot_owned_here =
            # False`) -- the worker releases it in its own `finally`.
            outcome = _FinalizeOutcome()
            slot_owned_here = False
            worker = threading.Thread(
                target=self._finalize_worker,
                args=(temp_path, dest, execution_deadline, outcome, self._finalize_slots),
                daemon=True,
            )
            worker.start()

            remaining = execution_deadline - time.monotonic()
            completed = outcome.event.wait(timeout=max(remaining, 0.0))

            with outcome.lock:
                if completed:
                    final_state = outcome.state
                    final_reason = outcome.reason
                elif outcome.state == "pending":
                    # The request's own timeout fired before the worker
                    # ever reached its commit-gate check -- abandon the
                    # call now, under the SAME lock the worker checks
                    # before issuing os.replace(), so the destination is
                    # guaranteed untouched (test (f)).
                    outcome.state = "abandoned"
                    final_state = "abandoned"
                    final_reason = None
                else:
                    # The worker had already moved past "pending" (into
                    # "committing", or -- a rare race -- all the way to
                    # "committed"/"aborted") by the time we took the lock,
                    # even though our own wait() timed out first.
                    final_state = outcome.state
                    final_reason = outcome.reason

            if final_state == "committed":
                return {"status": "ok", "result": {"dest_path": str(dest)}}
            if final_state == "committing":
                # R1 (module docstring / this method's own docstring): a
                # pre-deadline commit RESERVATION whose rename may land
                # after the deadline -- reported indeterminate, never
                # success; `commit` is a NEW top-level key, present ONLY
                # in this shape, so it is distinguishable from the
                # "never touched" (`"abandoned"`) shape below, which
                # carries no `commit` key at all (test (g) vs test (f)).
                return {
                    "status": "rejected",
                    "reason": "deadline_exceeded",
                    "commit": "indeterminate",
                    "detail": (
                        "snapshot() exceeded its request deadline after a commit was "
                        "reserved before the deadline; the rename may be issued and "
                        "completed after it. The destination is either the prior "
                        "file or the complete new snapshot, never a partial write"
                    ),
                    "remedy": "check dest_path directly to see which; retry snapshot() if needed",
                }
            if final_state == "abandoned":
                return {
                    "status": "rejected",
                    "reason": "deadline_exceeded",
                    "detail": "snapshot() did not complete within its request deadline",
                    "remedy": (
                        "retry snapshot(); if it persists, the store may be too "
                        "large for the current snapshot request deadline"
                    ),
                }
            # final_state == "aborted" -- the worker's own fsync/replace
            # failed (an OSError), or it found itself already abandoned/
            # past-deadline when it reached its commit-gate check.
            return {
                "status": "rejected",
                "reason": final_reason or "snapshot_failed",
                "detail": "snapshot() failed during finalize (fsync/replace)",
                "remedy": (
                    "retry snapshot(); if it persists, check disk space "
                    "and destination permissions"
                ),
            }
        finally:
            if slot_owned_here:
                self._finalize_slots.release()

    def _finalize_worker(
        self,
        temp_path: Path,
        dest: Path,
        execution_deadline: float,
        outcome: "_FinalizeOutcome",
        slots: threading.BoundedSemaphore,
    ) -> None:
        """The bounded finalize worker (#3194 round 5): runs `fsync` then
        `os.replace` OUTSIDE `_owner_lock` and outside the request thread
        entirely, on its own daemon thread, spawned by `_handle_snapshot()`
        once the backup-into-temp step has succeeded. Owns the finalize
        slot from the moment it is spawned (the caller already acquired it
        non-blocking before the backup began -- see `_handle_snapshot()`'s
        own docstring) and releases it here, in the outer `finally`, on
        EVERY exit path -- "the worker releases the slot when it exits,
        whenever the kernel lets it" (Borges's ruling, point 3).

        Commit-state protocol (Borges's ruling, point 4): `outcome.state`
        moves `"pending" -> "committing" -> "committed"` on success, or
        `"pending"/"abandoned" -> "aborted"` on any failure or on finding
        itself abandoned/past-deadline at the commit-gate check. Every
        read AND write of `outcome.state`/`outcome.reason` happens under
        `outcome.lock` -- the request thread (in `_handle_snapshot()`)
        touches the SAME object under the SAME lock, and the whole
        protocol depends on the two never observing or mutating it without
        holding that lock.

        Cleanup stays in ONE `finally`, keyed on `committed` (Borges's
        ruling, point 4's last clause) -- not an `except sqlite3.Error`/
        `except OSError` list at each failure site, which would miss
        whichever failure mode wasn't enumerated (point 5: "every error
        path cleans the temp file"). `outcome.event.set()` and the slot
        release ALSO live in this one `finally`, so they fire exactly
        once, on every exit path, regardless of which branch returned.
        """
        committed = False
        try:
            try:
                fsync_fd = os.open(str(temp_path), os.O_RDONLY)
                try:
                    os.fsync(fsync_fd)
                finally:
                    os.close(fsync_fd)
            except OSError:
                with outcome.lock:
                    outcome.state = "aborted"
                    outcome.reason = "snapshot_failed"
                return

            # The commit-point gate (Borges's ruling, point 4): checked
            # immediately after fsync, under `outcome.lock` -- the SAME
            # lock the request thread takes on its own timeout, so the
            # two can never disagree about whether the call is still
            # live. Checking the LIVE `abandoned` state here (not a
            # deadline snapshot captured at worker-start) is what
            # guarantees test (f)'s "dest never changes" property: if the
            # request thread got here first and set "abandoned", this
            # check sees it and never issues os.replace(), no matter what
            # this worker's own clock reads.
            with outcome.lock:
                if outcome.state == "abandoned" or time.monotonic() >= execution_deadline:
                    outcome.state = "aborted"
                    outcome.reason = "deadline_exceeded"
                    return
                outcome.state = "committing"

            # os.replace() runs OUTSIDE the lock -- Borges's ruling, R1:
            # no in-process primitive can check the time and rename
            # atomically, so a rename issued here may land after the
            # deadline; that residual is accepted, not closed, and is why
            # the request thread reports "indeterminate" rather than
            # "aborted" if it observes "committing" (test (g)).
            try:
                os.replace(str(temp_path), str(dest))
            except OSError:
                with outcome.lock:
                    outcome.state = "aborted"
                    outcome.reason = "snapshot_failed"
                return

            with outcome.lock:
                outcome.state = "committed"
                committed = True
        finally:
            if not committed:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass
            outcome.event.set()
            slots.release()


# ---------------------------------------------------------------------------
# __main__ entry point
# ---------------------------------------------------------------------------


# The ONE exception -> exit-code table `main()` uses, for `--preflight` and for `start()` alike
# (#3785, Borges's ruling on PR #3776): two hand-written tables had drifted (--preflight gave a
# planted pidfile 1, start() gave it 4). Looked up with isinstance, in order; none of these
# classes subclasses another (all are direct RuntimeError subclasses), so the order carries no
# meaning today, but a future subclass must be listed BEFORE its base. `--preflight` only ever
# raises the classes `check_start_refusals` raises; OwnerAlreadyRunning, OwnerAclNotStripped,
# OwnerStoreBehindSchema, OwnerStoreMaintenance, OwnerSetupFailed and OwnerStoreLockDirUnusable are start()-only.
# Owner* classes deliberately absent (OwnerStalePathUnsafe, OwnerPeerCredentialsMalformed,
# OwnerPythonTooOld) are not mapped and propagate.
_REFUSAL_EXIT: tuple[tuple[type[RuntimeError], int], ...] = (
    (OwnerAlreadyRunning, 1),
    (OwnerSocketPathTooLong, 1),
    (OwnerHomeTccProtected, 1),
    (OwnerAclNotStripped, 1),
    (OwnerPermissionUnsupported, 1),
    (OwnerPidfileNotRegular, EXIT_PATH_NOT_REGULAR),  # retrying cannot fix a planted path
    (OwnerPidfileNotWritable, EXIT_PATH_NOT_REGULAR),  # #4068: nor an unwritable one
    (OwnerStorePathNotRegular, EXIT_PATH_NOT_REGULAR),
    # Its own code (not 1, not os._exit): non-zero, so the supervisor retries while the first
    # migration finishes.
    (OwnerStoreBehindSchema, EXIT_STORE_BEHIND_SCHEMA),
    # #3882: its own code, retried with back-off while an offline repair holds the store.
    (OwnerStoreMaintenance, EXIT_STORE_MAINTENANCE),
    # S-2 (#2652): its own code, retried with back-off; only raised with `engramd.setup_via_owner` ON.
    (OwnerSetupFailed, EXIT_SETUP_FAILED),
    # #3882: an unusable lock directory is a planted path, the class exit 4 already names; not retried.
    (OwnerStoreLockDirUnusable, EXIT_PATH_NOT_REGULAR),
)


def _refusal_exit_code(exc: BaseException) -> int | None:
    """The exit code `_REFUSAL_EXIT` gives `exc`, or None if it is not a mapped refusal."""
    for cls, code in _REFUSAL_EXIT:
        if isinstance(exc, cls):
            return code
    return None


# #5058: every line the owner writes to its log carries a UTC prefix, `[YYYY-MM-DDTHH:MM:SSZ] ` (the
# launcher's own form). Two pieces, both installed/used only from `main()` (importing this module
# configures nothing): a root-logger handler, so ANY logger in the process (the read registry's,
# engram_core's, ...) is stamped, and `_stderr_line` for the owner's direct stderr lines.
_LOG_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _utc_stamp() -> str:
    return time.strftime(_LOG_TS_FORMAT, time.gmtime())


def _stderr_line(msg: str) -> None:
    """One line on stderr, `[<UTC>] <msg>`. The one place the owner writes a bare stderr line (a static
    test bans `print(..., file=sys.stderr)` in this module)."""
    sys.stderr.write(f"[{_utc_stamp()}] {msg}\n")
    sys.stderr.flush()


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime  # UTC whatever TZ is


class _CurrentStderrHandler(logging.Handler):
    """Writes to whatever `sys.stderr` is AT EMIT TIME (not the stream captured when it was built), so a
    swapped stderr (an in-process caller of `main()` capturing it) is never written to through a stale handle."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stderr.write(self.format(record) + "\n")
            sys.stderr.flush()
        except Exception:
            self.handleError(record)


def _configure_service_logging() -> None:
    """Root-logger handler with the UTC prefix. Idempotent (a second call replaces ours, never stacks).
    The root level is left alone: the threshold stays WARNING, as before; this adds a time, not volume."""
    root = logging.getLogger()
    _remove_service_logging()
    handler = _CurrentStderrHandler(level=logging.WARNING)  # the handler's own floor: a logger that sets itself to INFO stays quiet
    handler.setFormatter(_UtcFormatter(fmt="[%(asctime)s] %(message)s", datefmt=_LOG_TS_FORMAT))
    root.addHandler(handler)


def _remove_service_logging() -> None:
    root = logging.getLogger()
    for h in [h for h in root.handlers if isinstance(h, _CurrentStderrHandler)]:
        root.removeHandler(h)


def main(argv: list[str] | None = None) -> int:
    """The service entry. The UTC-stamping root handler lives exactly as long as this call (#5058): an
    in-process caller (a test) gets its logging back unchanged when `main()` returns."""
    _configure_service_logging()
    try:
        return _main(argv)
    finally:
        _remove_service_logging()


def _main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    owner = EngramdOwner()
    refusals = tuple(cls for cls, _code in _REFUSAL_EXIT)
    if "--preflight" in args:
        # #3709: run only the refusals start() makes before it touches anything
        # (ENGRAM_HOME from the environment). Mutates nothing; silent exit 0
        # when start() would get past them, else the owner's own reason on
        # stderr and the code `_REFUSAL_EXIT` gives it (the same one start() gives).
        try:
            owner.check_start_refusals()
        except refusals as exc:
            _stderr_line(f"[engramd] {exc}")
            return _refusal_exit_code(exc)
        except NotADirectoryError as exc:
            # #3780: the pidfile path sits under something that is not a directory (ENGRAM_HOME is
            # a regular file, or a path component is). The `lstat` in check 4 raised ENOTDIR and it
            # escaped as a traceback (still exit 1). One line, same style, same exit code (1).
            _stderr_line(f"[engramd] refusing to start: a path the preflight checks under ENGRAM_HOME has a "
                         f"component that is not a directory (e.g. the pidfile path {owner.pid_path}; "
                         f"{exc.strerror or 'ENOTDIR'}); nothing was bound. Fix ENGRAM_HOME and start again")
            return 1
        return 0
    try:
        owner.start(install_signal_handlers=True)
    except refusals as exc:
        if isinstance(exc, OwnerSetupFailed):
            # S-2 (#2652): ONE line at ERROR level (the service handler adds the UTC time, so each supervisor
            # retry is a separate, dated line: the attempt is visible without a counter file) carrying the exit
            # code and the capped, path-free reason. The supervisor logs the exit status itself.
            logging.getLogger("engramd_owner").error(
                "engramd owner: exit %d (setup failed): %s", EXIT_SETUP_FAILED, exc)
            return _refusal_exit_code(exc)
        _stderr_line(f"[engramd] {exc}")
        return _refusal_exit_code(exc)
    if not owner._stop_requested.is_set():  # #4282: start() already ran the pending stop; not listening
        _stderr_line(f"[engramd] listening on {owner.socket_path} (pid {os.getpid()})")
    owner.wait_forever()
    # Reading _displaced right after wait_forever() is safe because stop()
    # (and so _cleanup(), which can set the flag) runs in the signal handler
    # on THIS main thread before wait_forever() returns. If stop() is ever
    # called from another thread, wait for its cleanup to finish before this
    # read, or finalization could close parked connections.
    if owner._displaced or owner._publish_stuck:
        # #3240 item 2: skip interpreter finalization. The connections are
        # parked in _DISPLACED_CONNECTIONS_KEEPALIVE (displaced substrate, or
        # a snapshot-publish build that did not end while `_owner_lock` could
        # not be got, whoever held it, #5100 slice 3), but finalization would still close them (and the last
        # close checkpoints an orphan WAL over newer data, or closes under a
        # read still running on the connection). When the lock was
        # got, the connections were closed (#5514); the build's thread is still
        # writing files and must not run beside a next owner, so this exit is
        # the same. Socket and pidfile were already removed by _cleanup(). The
        # exit status tells the supervisor which case this is: EXIT_DISPLACED
        # means "restart against the new store", so a stuck build alone exits 0.
        if owner._displaced:
            _stderr_line(
                f"[engramd] exiting WITHOUT closing the store connections: the "
                f"substrate was displaced (exit {EXIT_DISPLACED}); restart the "
                f"owner against the current store"
            )
            code = EXIT_DISPLACED
        elif getattr(owner, "_publish_stuck_conns_closed", False):
            _stderr_line(
                "[engramd] exiting without finalization: a snapshot publish build was still running "
                "at shutdown; the store connections were closed (exit 0)"
            )
            code = 0
        else:
            _stderr_line(
                "[engramd] exiting WITHOUT closing the store connections: a snapshot publish "
                "build was still running at shutdown (exit 0)"
            )
            code = 0
        sys.stderr.flush()
        sys.stdout.flush()
        os._exit(code)
    return 0


if __name__ == "__main__":
    sys.exit(main())
