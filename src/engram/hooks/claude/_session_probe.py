"""The session-start probe: is the running owner, or the store, behind the installed tree? (#5318)

Every fire reads three values and prints nothing when they agree:

  * the store's schema version: the owner's typed `user_version` read when the owner answers; a raw
    `mode=ro` sqlite open only when it is down. Never the store's normal open and never engram_core,
    because that open migrates the store. The raw read does not migrate or modify the store (on a WAL
    store it can still leave -shm/-wal files beside it).
  * the tree's LATEST_SCHEMA_VERSION, parsed from the text of engram_core.py (never imported).
  * the owner's build identity (`ping`) against the tree's build manifest, equality only.

The only schema comparison is store < tree, so a store AHEAD of the installed tree is not reported.

Plus a restart-loop signal from the owner's systemd user unit. Silent when there is no owner socket
and no owner-backed flag is on. Every line is a fixed string; the only variable parts are validated
integers. An owner reply is self-reported and is never echoed.

The tree is the one THIS file was shipped in (never an environment variable, a checkout or a cache):
hooks/ under the plugin root once installed, hooks/claude/ under src/engram in a source checkout.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from _hooklib import atomic_write_json, connect_regular_ro, open_regular_text, read_regular_text

PING_TIMEOUT_S = 0.2  # each owner call; a hung owner costs one of these
SYSTEMCTL_TIMEOUT_S = 1.0  # further capped by what is left of the budget
BASELINE_NAME = "owner-restart-count.json"
_SOURCE_READ_CAP = 8 * 1024 * 1024
_MAX_VERSION = 2 ** 31 - 1  # PRAGMA user_version is a signed 32-bit value
_LATEST_RE = re.compile(r"^LATEST_SCHEMA_VERSION[ \t]*=[ \t]*([0-9]{1,9})[ \t]*(?:#.*)?$", re.M)
_ASSIGN_RE = re.compile(r"^LATEST_SCHEMA_VERSION[ \t]*=", re.M)

_W = "⚠️  ENGRAM substrate health: "
_I = "ℹ️  ENGRAM substrate health: "
MANIFEST_LINE = (_I + "cannot read a build identity from the installed tree's manifest, so the owner daemon "
                 "cannot be compared with it; rebuild or reinstall the plugin (restarting the owner does "
                 "not fix this).")
TREE_SCHEMA_LINE = (_I + "cannot tell which store schema version the installed tree needs "
                    "(LATEST_SCHEMA_VERSION not readable in engram_core.py).")
# engram_build_identity.UNKNOWN_LINE with this module's prefix (a test pins the two): needed when that
# module cannot be imported, or the owner never answered.
OWNER_UNKNOWN_LINE = _I + "cannot tell which build the running owner daemon is from; restart the owner."
_NO_ACCESS = (_I + "cannot tell which build the running owner daemon is from: this session cannot "
              "open its socket ({why}); restarting the owner does not fix this.")
# Ping refusals a restart cannot fix -> the fixed words for them.
_NO_ACCESS_REASONS = {"permission": "permission denied", "local": "local socket error"}
STORE_SCHEMA_LINE = _I + "cannot tell the store's schema version."
SKIPPED_LINE = (_I + "the owner and store check did not finish inside the session-start time budget; "
                "what it did not report is unknown.")
_BEHIND = (_W + "the store is at schema version {store:d} and the installed tree needs {tree:d}. "
           "First migrate the store: {step}. Then restart the owner.")
_LOOP = (_W + "the owner daemon's service unit is failing or restarting in a loop (restart count "
         "{count:d}); read its journal, then restart the owner.")
_RESTARTED = (_I + "the owner daemon's service unit restarted since the last session start (restart "
              "count {count:d}); {now}read its journal.")
_RUNNING_STATES = ("active", "reloading")


def tree_dir() -> Path:
    """The tree this file belongs to, from its own two known positions; no upward search."""
    here = Path(__file__).resolve().parent
    if here.name == "claude" and here.parent.name == "hooks":
        return here.parent.parent  # source checkout
    return here.parent  # installed: <root>/hooks/


def _valid_version(value) -> "int | None":
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_VERSION:
        return value
    return None


def tree_schema_version(root: Path) -> "int | None":
    """The one top-level `LATEST_SCHEMA_VERSION = <int>` of the tree's engram_core.py; None if the
    file cannot be read or does not hold exactly one such literal."""
    try:
        with open_regular_text(root / "engram_core.py", encoding="utf-8") as f:
            text = f.read(_SOURCE_READ_CAP)
    except (OSError, ValueError):
        return None
    values = _LATEST_RE.findall(text)
    if len(values) != 1 or len(_ASSIGN_RE.findall(text)) != 1:
        return None
    return int(values[0])


class _Fire:
    """One probe: the budget, the lines, and whether anything was skipped for lack of time."""

    def __init__(self, deadline: float, mono):
        self.deadline, self.mono = deadline, mono
        self.lines: list = []
        self.skipped = False

    def left(self, cap: float) -> float:
        """min(cap, budget left); 0.0, and remembered as skipped, when the budget is spent."""
        left = self.deadline - self.mono()
        if left <= 0:
            self.skipped = True
            return 0.0
        return min(cap, left)


def _remedy(root: Path):
    """The tree's engramd_remedy module."""
    if str(root) not in sys.path:
        sys.path.append(str(root))
    import engramd_remedy
    return engramd_remedy


def _source_without_manifest(root: Path) -> bool:
    """A source checkout has no build manifest to compare with, by design: nothing to say."""
    try:
        return _remedy(root).detect_tree(root) == "source"
    except (Exception, SystemExit):  # noqa: BLE001
        return False


def _migrate_step(root: Path) -> str:
    """The remedy module's migrate step for this TREE's shape (never this process's environment)."""
    try:
        remedy = _remedy(root)
        return remedy.migrate_step(remedy.detect_tree(root))
    except (Exception, SystemExit):  # noqa: BLE001
        return "restart whatever runs server.py, then call any engram tool"


def _ask_owner(fire: _Fire, load_client, socket_path: Path):
    """-> (state, client, ping result or None). state: "up", "down" (nothing listening), "unknown"
    (it did not answer usably: hung, busy, refusing), a key of _NO_ACCESS_REASONS, or "skipped"."""
    timeout = fire.left(PING_TIMEOUT_S)
    if not timeout:
        return "skipped", None, None
    try:
        client = load_client()
        reply = client.read("ping", {}, timeout=timeout, socket_path=socket_path)
        if isinstance(reply, client.Ok):
            return "up", client, reply.result
        if isinstance(reply, client.Unavailable):
            if reply.reason == "down":
                return "down", None, None
            if reply.reason in _NO_ACCESS_REASONS:
                return reply.reason, None, None
    except (Exception, SystemExit):  # noqa: BLE001 -- an advisory probe never breaks the hook
        pass
    return "unknown", None, None


def _identity_line(root: Path, ping) -> "str | None":
    """The line for an owner that answered `ping`; None when its build is the tree's."""
    if str(root) not in sys.path:
        sys.path.append(str(root))
    try:
        import engram_build_identity as identity
        tree = identity.read_manifest_identity(root)
        if not tree:
            return MANIFEST_LINE
        check = identity.compare_build_identity(ping, tree)
        if check.line is None:
            return None
        prefix = _W if check.outcome == identity.STALE else _I
        return prefix + check.line.removeprefix("ENGRAM: ")
    except (Exception, SystemExit):  # noqa: BLE001
        return OWNER_UNKNOWN_LINE


def _store_version(fire: _Fire, home: Path, state: str, client, socket_path: Path):
    """-> (version or None, unknown). (None, False) is "no store" or "no time": nothing to say."""
    timeout = fire.left(PING_TIMEOUT_S)
    if not timeout:
        return None, False
    try:
        if state == "up":
            reply = client.read("user_version", {}, timeout=timeout, socket_path=socket_path)
            version = None
            if isinstance(reply, client.Ok) and isinstance(reply.result, dict):
                version = _valid_version(reply.result.get("user_version"))
        elif state == "down":
            if not os.path.lexists(home / "knowledge.db"):
                return None, False
            conn = connect_regular_ro(os.path.join(str(home), "knowledge.db"), timeout=timeout)
            try:
                version = _valid_version(conn.execute("PRAGMA user_version").fetchone()[0])
                if version == 0:
                    # An empty shell is no store. PRAGMA table_list (SQLite 3.37+) because this read is
                    # only ever run here: the owner's read registry refuses sqlite_master templates. It
                    # always lists main.sqlite_schema, so no rows at all means "cannot tell".
                    rows = conn.execute("PRAGMA table_list").fetchall()
                    if not rows:
                        return None, True
                    if not any(r[0] == "main" and not r[1].startswith("sqlite_") for r in rows):
                        return None, False
            finally:
                conn.close()
        else:
            return None, True  # an owner may be there: never open behind its back
    except (Exception, SystemExit):  # noqa: BLE001
        return None, True
    return version, version is None


def _read_baseline(home: Path) -> "int | None":
    try:
        value = json.loads(read_regular_text(home / BASELINE_NAME, encoding="utf-8"))["nrestarts"]
    except (Exception, SystemExit):  # noqa: BLE001 -- absent or corrupt: no baseline
        return None
    return _valid_version(value)


def _unit_state(fire: _Fire, home: Path, root: Path):
    """-> (NRestarts, ActiveState) of this home's owner unit, or None when unknown: not Linux, no
    systemctl or user bus, or a unit that is not `loaded` (an ABSENT unit answers rc 0 with
    NRestarts=0, so that is never a count)."""
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return None
    timeout = fire.left(SYSTEMCTL_TIMEOUT_S)
    if not timeout:
        return None
    try:
        # Only the unit's NAME: the remedy module's launcher detection reads the OWNER's own
        # environment and cgroup, and would misreport from this process.
        unit = _remedy(root).owner_unit_name(home, env=os.environ, tree_dir=root, timeout=timeout)
        timeout = fire.left(SYSTEMCTL_TIMEOUT_S)
        if unit is None or not timeout:
            return None
        done = subprocess.run(
            ["systemctl", "--user", "show", "-p", "NRestarts", "-p", "ActiveState", "-p", "LoadState", unit],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
        props = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        count = props.get("NRestarts", "")
        if done.returncode != 0 or props.get("LoadState") != "loaded" or not re.fullmatch(r"[0-9]{1,9}", count):
            return None
        return int(count), props.get("ActiveState", "")
    except (Exception, SystemExit):  # noqa: BLE001
        return None


def _socket_may_exist(socket_path: Path) -> bool:
    """False only when the path is certainly absent. A directory this user cannot search does not
    say that (`os.path.exists` reads it as absent), so the client is left to classify it."""
    try:
        os.stat(socket_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def probe(engram_home: str, *, deadline: float, mono, load_client, any_owner_flag_on: bool):
    """-> (lines, restart count to store or None). `deadline` is on the `mono` clock. The caller
    stores the count with `store_restart_count` only after the lines were written out."""
    home = Path(engram_home)
    socket_path = home / "run" / "engramd.sock"  # engramd_client.socket_path_for_home, without the import
    has_socket = _socket_may_exist(socket_path)
    if not has_socket and not any_owner_flag_on:
        return [], None
    fire = _Fire(deadline, mono)
    root = tree_dir()

    state, client, ping = _ask_owner(fire, load_client, socket_path) if has_socket else ("down", None, None)
    if state not in ("down", "skipped") and not _source_without_manifest(root):
        if state == "up":
            line = _identity_line(root, ping)
        elif state == "unknown":
            line = OWNER_UNKNOWN_LINE
        else:
            line = _NO_ACCESS.format(why=_NO_ACCESS_REASONS[state])
        if line:
            fire.lines.append(line)

    if state != "skipped":
        tree = tree_schema_version(root)
        store, unknown = _store_version(fire, home, state, client, socket_path)
        if tree is None:
            fire.lines.append(TREE_SCHEMA_LINE)
        if unknown:
            fire.lines.append(STORE_SCHEMA_LINE)
        elif tree is not None and store is not None and store < tree:
            fire.lines.append(_BEHIND.format(store=store, tree=tree, step=_migrate_step(root)))

    count = None
    unit = _unit_state(fire, home, root)
    if unit is not None:
        count, active = unit
        stored = _read_baseline(home)
        if active in ("activating", "failed"):
            fire.lines.append(_LOOP.format(count=count))
        elif stored is not None and count > stored:
            now = "it is running now; " if active in _RUNNING_STATES else ""
            fire.lines.append(_RESTARTED.format(count=count, now=now))

    if fire.skipped:
        fire.lines.append(SKIPPED_LINE)
    return fire.lines, count


def store_restart_count(engram_home: str, count: int) -> None:
    """Atomically record the owner unit's restart count for the next session. Never raises."""
    try:
        atomic_write_json(Path(engram_home) / BASELINE_NAME, {"nrestarts": count})
    except Exception:  # noqa: BLE001 -- unwritable: the next session has no newer baseline
        pass
