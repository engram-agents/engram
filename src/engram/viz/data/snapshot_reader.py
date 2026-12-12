"""viz.data.snapshot_reader: the one place viz opens a published snapshot (engram#5100, slice 4).

Viz never opens a live store. A seat's owner publishes files; this module is the only reader of
them. Every open runs the checks below in this order, and the first failure is the named reason
(`Refused.reason`); the seat is then shown as "unavailable: <reason>", never skipped silently.

Shared file `<root>/<name>/latest.db` (the root comes from `--snapshot-root`):
  1. the root is a real directory (lstat, never a symlink), owned by root or by the uid viz runs
     as, with no group or other write bit; then every ancestor, from the root's parent up to the
     first one owned by a different uid (or to `/`), has no group or other write bit, and a
     refusal names the component. That first foreign-owned ancestor, where the walk stops, is
     itself refused when it is group- or other-writable and not sticky (`/tmp` is sticky and
     stays accepted). Otherwise an account that can write a parent could rename the
     root and put a tree of its own in its place. Read at every discovery and every open, so a
     root replaced after startup is refused.
     Before any of that, a path with a `..` component is refused by name (`root_path_dotdot`:
     pass the resolved path), because making a path absolute collapses `..` lexically while the
     kernel resolves it after any symlink before it, so the check and the `scandir` and `open`
     that follow would read two different paths. Then the path is walked as GIVEN (made absolute,
     never resolved), component by component from `/`, with `lstat`, and the first symlink
     component is refused by name (`root_path_symlink`: resolve the path and pass the real path);
     a component that does not exist is `root_missing`. Residual, stated: a symlink planted between this check
     and an open is not closed by any path check; the per-entry `O_NOFOLLOW` covers entries.
  2. `<name>` matches `[a-z0-9][a-z0-9_-]{0,63}` (an uppercase letter is "unavailable: name",
     intended); the seat directory is a real directory, not a symlink.
  3. `latest.db` is a regular file (lstat), not a symlink, with one link, and its owner equals the
     seat directory's owner.
  4. no sibling of `latest.db` has a name that starts with `latest.db` (`-wal`, `-shm`,
     `-journal` and any suffix a later version adds).
  5. the file is opened with O_NOFOLLOW and the checks are repeated on `fstat` of that
     descriptor (a mismatch is `changed_after_check`, never a SQLite error); then it is opened
     through `connect_ro(path, immutable=True)` and nothing else (a hand-built URI would reopen
     #3513, where a `?` or `#` in the path dropped `mode=ro`).
  6. `snapshot_meta` is the FIRST statement run on the connection: the view and schema version
     must be one this reader accepts (`narrow`, `full`, each with its version; an `own` file in
     the shared root is refused by name) before any other table is read. That check is what
     refuses a live store renamed into place, which has one link and a matching owner.
  7. every SQLite error on this path has a named reason.

The own file `<home>/snapshots/own.db` is read only for the seat viz runs as, and only from the
home the home resolver gives, never from a flag or the snapshot root. Chain: the home and
`snapshots/` are each a real directory owned by viz's uid with no group or other write bit
(`snapshots/` exactly 0700), `own.db` is a regular file, one link, mode 0600, owned by viz's uid
and by the owner of `snapshots/`, and no sibling name starts with `own.db`. No other seat's own
file is ever looked for. Present-but-refused never falls back silently: `resolve_seat` shows the
named reason, and a shared view on the same page is labelled "in place of the refused own view".

Three things a reader of this file must not forget (from the security reads of the slice):
  * `immutable=1` is safe only because slice 1 publishes by `os.replace` onto the final name, so
    nothing is ever at that name but a complete snapshot. If a publisher ever writes in place,
    every reader gains torn reads, so a change to the publish step is a reader-safety change.
  * The own file is published by the same staged replace (`mkstemp` in the destination
    directory, then replace onto the final name), so `immutable=True` is safe on `own.db` for
    the same reason as on `latest.db`, and a change to the publish order is a reader-safety
    change on both.
  * A seat is a uid. Two ENGRAM homes under one uid are outside this boundary: no filesystem
    check separates them, and "owned by viz's uid" stops discriminating. This host gives each
    agent its own uid; a multi-seat uid deployment is not protected by these checks.

The accepted (view, schema version) set is built from the publisher's own constants at call time
(`accepted_versions`), never re-declared here: the one version before each is accepted too.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .sqlite_ro import connect_ro



class _Publisher:
    """The publisher's own modules (`engram_snapshot_narrow`, `engram_snapshot_views`), imported
    on first use. They are flat runtime modules: importable where `src/engram` (or the plugin
    root) is on sys.path, not when only `src` is (`python -m engram.viz.server` from a checkout),
    where they cannot resolve their own sibling imports. Importing them at module load would make
    `viz.agents` unimportable there; this way the process starts and every open names the
    problem (`publisher_unavailable`) instead."""

    def __init__(self, flat: str):
        self._flat = flat
        self._mod = None

    def _load(self):
        if self._mod is None:
            import importlib
            try:
                self._mod = importlib.import_module(self._flat)
            except ImportError:
                try:
                    self._mod = importlib.import_module("engram." + self._flat)
                except ImportError as exc:
                    raise Refused("publisher_unavailable",
                                  f"{self._flat} cannot be imported here ({exc})")
        return self._mod

    def __getattr__(self, name):
        return getattr(self._load(), name)


_nr = _Publisher("engram_snapshot_narrow")
_views = _Publisher("engram_snapshot_views")

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
SHARED_FILE = "latest.db"
FUTURE_SKEW_SECONDS = 300  # a built_at this far ahead of the wall clock is shown as the future
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


class Refused(Exception):
    """A named refusal. `reason` is one short token, `detail` says what was found."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class NotPublished(Exception):
    """There is no own file to read (the seat has none, which is not a refusal)."""


def viz_uid() -> int:
    return os.geteuid()


def accepted_versions() -> dict:
    """{view: frozenset(schema versions)} from the publisher's constants, read now: each
    constant, and the one version before it (a version below 1 never existed)."""

    def pair(v):
        return frozenset(x for x in (v - 1, v) if x >= 1)

    return {
        _nr.VIEW: pair(_nr.SCHEMA_VERSION),
        _views.FULL_VIEW: pair(_views.FULL_SCHEMA_VERSION),
        _views.OWN_VIEW: pair(_views.OWN_SCHEMA_VERSION),
    }


# --- the root and the chain above it --------------------------------------------------------


def _lstat(path, reason_missing):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        raise Refused(reason_missing, f"{path} does not exist")
    except OSError as exc:
        raise Refused(reason_missing, f"cannot stat {path}: {type(exc).__name__}: {exc}")


def _walk_given_path(root) -> None:
    """Refuse the first symlink among the components ABOVE the root, walking the path as given
    (absolute, never `realpath`) from `/` down, bounded to the path's own components. The root's
    own last component is left to `check_root`, which keeps its `root_symlink` reason."""
    parts = [p for p in root.split(os.sep) if p]
    cur = os.sep
    for comp in parts[:-1]:
        cur = os.path.join(cur, comp)
        st = _lstat(cur, "root_missing")
        if stat.S_ISLNK(st.st_mode):
            raise Refused("root_path_symlink",
                          f"root path component {cur} is a symlink; resolve the path and pass "
                          "the real path")


def check_root(root, *, uid=None) -> None:
    """The root checks and the chain above it; raises Refused with the first failure."""
    uid = viz_uid() if uid is None else uid
    given = os.fspath(root)
    if ".." in given.split(os.sep):
        raise Refused("root_path_dotdot", f"{given} has a '..' component; resolve the path and "
                      "pass the real path")
    root = os.path.abspath(given)
    _walk_given_path(root)
    st = _lstat(root, "root_missing")
    if stat.S_ISLNK(st.st_mode):
        raise Refused("root_symlink", f"{root} is a symlink, expected a real directory")
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("root_not_directory", f"{root} is not a directory")
    if st.st_uid not in (0, uid):
        raise Refused("root_owner", f"{root} is owned by uid {st.st_uid}, expected root (0) "
                      f"or viz's uid {uid}")
    if st.st_mode & 0o022:
        raise Refused("root_writable", f"{root} has mode {oct(stat.S_IMODE(st.st_mode))}: a "
                      "group or other account can write it")
    owner = st.st_uid
    # No component is a symlink (walked above), so the given path is the resolved path.
    parent = os.path.dirname(root)
    while True:
        pst = _lstat(parent, "root_missing")
        if pst.st_uid != owner:
            # The first ancestor owned by a different uid ends the walk, but its own mode is
            # still read: writable and not sticky means that account can swap what is below it.
            if pst.st_mode & 0o022 and not pst.st_mode & stat.S_ISVTX:
                raise Refused("ancestor_writable", f"{parent} (above the snapshot root, owned "
                              f"by another uid) has mode {oct(stat.S_IMODE(pst.st_mode))}: a "
                              "group or other account can write it and it is not sticky")
            break
        if pst.st_mode & 0o022:
            raise Refused("ancestor_writable", f"{parent} (above the snapshot root) has mode "
                          f"{oct(stat.S_IMODE(pst.st_mode))}: a group or other account can "
                          "write it")
        up = os.path.dirname(parent)
        if up == parent:
            break
        parent = up


@dataclass
class SeatEntry:
    name: str
    path: str
    refusal: "Refused | None" = None


def _name_refusal(name):
    if not NAME_RE.match(name):
        return Refused("name", f"{name!r} does not match [a-z0-9][a-z0-9_-]{{0,63}}")
    return None


def list_seats(root, *, uid=None) -> list:
    """The root's immediate subdirectories (no-follow scandir plus lstat, never a glob), each
    with the refusal its name or type earns, or None. Raises Refused if the root is refused."""
    root = os.fspath(root)
    check_root(root, uid=uid)
    out = []
    with os.scandir(root) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                continue  # a file is not a seat
            refusal = _name_refusal(entry.name)
            if refusal is None and stat.S_ISLNK(st.st_mode):
                refusal = Refused("seat_dir_symlink", f"{entry.path} is a symlink")
            out.append(SeatEntry(entry.name, entry.path, refusal))
    return sorted(out, key=lambda e: e.name)


# --- the file checks, shared by both paths ----------------------------------------------------


@dataclass(frozen=True)
class _Reasons:
    symlink: str
    not_regular: str
    hardlinks: str
    owner: str
    sidecar: str
    file_mode: str = ""
    missing: str = ""


_SHARED_REASONS = _Reasons("latest_symlink", "latest_not_regular", "latest_hardlinks",
                           "latest_owner", "sidecar", "", "latest_missing")
_OWN_REASONS = _Reasons("own_symlink", "own_not_regular", "own_hardlinks", "own_owner",
                        "own_sidecar", "own_file_mode", "")


def _check_file(path, dir_path, dir_uid, rs: _Reasons, *, want_uid=None, want_mode=None):
    """lstat checks in contract order, then the sibling-prefix listing; returns the lstat."""
    base = os.path.basename(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if rs.missing:
            raise Refused(rs.missing, f"{path} does not exist")
        raise NotPublished(path)
    except OSError as exc:
        raise Refused(rs.not_regular, f"cannot stat {path}: {type(exc).__name__}: {exc}")
    if stat.S_ISLNK(st.st_mode):
        raise Refused(rs.symlink, f"{path} is a symlink (never followed)")
    if not stat.S_ISREG(st.st_mode):
        raise Refused(rs.not_regular, f"{path} is not a regular file "
                      f"(mode {oct(st.st_mode)})")
    if st.st_nlink != 1:
        raise Refused(rs.hardlinks, f"{path} has {st.st_nlink} links, expected 1")
    if want_uid is not None and st.st_uid != want_uid:
        raise Refused(rs.owner, f"{path} is owned by uid {st.st_uid}, expected viz's uid "
                      f"{want_uid}")
    if st.st_uid != dir_uid:
        raise Refused(rs.owner, f"{path} is owned by uid {st.st_uid}, but its directory by "
                      f"uid {dir_uid}")
    if want_mode is not None and stat.S_IMODE(st.st_mode) != want_mode:
        raise Refused(rs.file_mode, f"{path} has mode {oct(stat.S_IMODE(st.st_mode))}, "
                      f"expected {oct(want_mode)}")
    try:
        siblings = sorted(n for n in os.listdir(dir_path) if n.startswith(base) and n != base)
    except OSError as exc:
        raise Refused(rs.sidecar, f"cannot list {dir_path}: {type(exc).__name__}: {exc}")
    if siblings:
        raise Refused(rs.sidecar, f"{dir_path} holds {siblings} beside {base}: a published "
                      "snapshot has no sibling whose name starts with its own")
    return st


def _same_file(a, b):
    return ((a.st_dev, a.st_ino, a.st_nlink, a.st_uid, stat.S_IFMT(a.st_mode),
             stat.S_IMODE(a.st_mode))
            == (b.st_dev, b.st_ino, b.st_nlink, b.st_uid, stat.S_IFMT(b.st_mode),
                stat.S_IMODE(b.st_mode)))


def _sqlite_refusal(exc, where="snapshot"):
    msg = str(exc)
    low = msg.lower()
    if "not a database" in low or "encrypted" in low:
        reason = "not_a_database"
    elif "no such table" in low:
        reason = "no_snapshot_meta"
    elif "no such column" in low:
        reason = "snapshot_meta_columns"
    elif "malformed" in low or "corrupt" in low:
        reason = "corrupt"
    elif "locked" in low or "busy" in low:
        reason = "locked"
    else:
        reason = "sqlite_error"
    return Refused(reason, f"{type(exc).__name__}: {msg}")


# --- the open ------------------------------------------------------------------------------


@dataclass
class Snapshot:
    conn: sqlite3.Connection
    kind: str  # "shared" or "own"
    path: str
    view: str
    schema_version: int
    built_at: str
    built_dt: datetime
    interval_minutes: "int | None"
    age_seconds: int
    stale: "bool | None"
    future: bool

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def freshness(self) -> dict:
        return {"view": self.view, "schema_version": self.schema_version,
                "built_at": self.built_at, "interval_minutes": self.interval_minutes,
                "age_seconds": self.age_seconds, "stale": self.stale, "future": self.future,
                "kind": self.kind}


def _utcnow():
    return datetime.now(timezone.utc)


def _open_checked(path, dir_path, dir_uid, rs, kind, *, now, want_uid=None, want_mode=None):
    st = _check_file(path, dir_path, dir_uid, rs, want_uid=want_uid, want_mode=want_mode)
    try:
        # O_NONBLOCK: a file swapped for a FIFO after the lstat must not block this thread; the
        # fstat comparison below then refuses it.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                     | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise Refused("changed_after_check", f"{path} could not be opened without following a "
                      f"link: {type(exc).__name__}: {exc}")
    try:
        if not _same_file(st, os.fstat(fd)):
            raise Refused("changed_after_check", f"{path} is not the file the checks saw: the "
                          "opened descriptor disagrees with the lstat that passed")
        try:
            conn = connect_ro(path, immutable=True)
        except (sqlite3.Error, OSError) as exc:
            raise _sqlite_refusal(exc)
        try:
            snap = _read_meta(conn, path, kind, now)
            if not _same_file(st, os.fstat(fd)):
                raise Refused("changed_after_check", f"{path} changed while it was opened")
            now_st = os.lstat(path)
            if (now_st.st_dev, now_st.st_ino) != (st.st_dev, st.st_ino):
                raise Refused("changed_after_check", f"{path} was replaced while it was opened")
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        return snap
    finally:
        os.close(fd)


def _read_meta(conn, path, kind, now) -> Snapshot:
    """The view and schema check. Its SELECT is the FIRST statement run on the connection."""
    try:
        rows = conn.execute(
            "SELECT view, schema_version, built_at, interval_minutes FROM snapshot_meta"
        ).fetchall()
    except sqlite3.Error as exc:
        raise _sqlite_refusal(exc)
    if len(rows) != 1:
        raise Refused("snapshot_meta_rows", f"snapshot_meta holds {len(rows)} rows, expected 1")
    view, version, built_at, interval = rows[0]
    accepted = accepted_versions()
    if kind == "shared":
        if view == _views.OWN_VIEW:
            raise Refused("own_view_in_shared_root", f"{path} says view 'own': an own file is "
                          "never read from the shared root")
        if view not in (_nr.VIEW, _views.FULL_VIEW):
            raise Refused("view", f"{path} says view {view!r}, expected 'narrow' or 'full'")
    elif view != _views.OWN_VIEW:
        raise Refused("own_wrong_view", f"{path} says view {view!r}, expected 'own'")
    if version not in accepted[view]:
        raise Refused("schema_version", f"{path} says view {view!r} schema version {version!r}, "
                      f"expected one of {sorted(accepted[view])}")
    try:
        built = datetime.strptime(built_at, _TS_FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise Refused("built_at", f"built_at is {built_at!r}, expected {_TS_FMT}")
    interval_ok = isinstance(interval, int) and not isinstance(interval, bool) and interval > 0
    age = int((now - built).total_seconds())
    future = age < -FUTURE_SKEW_SECONDS
    stale = (age > 2 * interval * 60 and not future) if interval_ok else None
    return Snapshot(conn, kind, os.fspath(path), view, version, built_at, built,
                    interval if interval_ok else None, age, stale, future)


def open_shared(root, name, *, uid=None, now=None) -> Snapshot:
    """Run every shared-file check in order and open `<root>/<name>/latest.db`."""
    uid = viz_uid() if uid is None else uid
    now = now or _utcnow()
    root = os.fspath(root)
    check_root(root, uid=uid)
    refusal = _name_refusal(name)
    if refusal is not None:
        raise refusal
    seat_dir = os.path.join(root, name)
    st = _lstat(seat_dir, "seat_dir_missing")
    if stat.S_ISLNK(st.st_mode):
        raise Refused("seat_dir_symlink", f"{seat_dir} is a symlink (never followed)")
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("seat_dir_not_directory", f"{seat_dir} is not a directory")
    return _open_checked(os.path.join(seat_dir, SHARED_FILE), seat_dir, st.st_uid,
                         _SHARED_REASONS, "shared", now=now)


def _own_dir_checks(home, uid):
    """The chain from the resolved home down to `snapshots/` (amendment 2, [A]). Returns the
    lstat of `snapshots/`; raises NotPublished when there is nothing there."""
    try:
        hst = os.lstat(home)
    except FileNotFoundError:
        raise NotPublished(home)
    except OSError as exc:
        raise Refused("home_not_directory", f"cannot stat {home}: {type(exc).__name__}: {exc}")
    if stat.S_ISLNK(hst.st_mode):
        raise Refused("home_symlink", f"{home} is a symlink, expected a real directory")
    if not stat.S_ISDIR(hst.st_mode):
        raise Refused("home_not_directory", f"{home} is not a directory")
    if hst.st_uid != uid:
        raise Refused("home_owner", f"{home} is owned by uid {hst.st_uid}, expected viz's uid "
                      f"{uid}")
    if hst.st_mode & 0o022:
        raise Refused("home_writable", f"{home} has mode {oct(stat.S_IMODE(hst.st_mode))}: a "
                      "group or other account can write it")
    snaps = os.path.join(home, _views.OWN_DIRNAME)
    try:
        sst = os.lstat(snaps)
    except FileNotFoundError:
        raise NotPublished(snaps)
    except OSError as exc:
        raise Refused("own_dir_not_directory", f"cannot stat {snaps}: {type(exc).__name__}: {exc}")
    if stat.S_ISLNK(sst.st_mode):
        raise Refused("own_dir_symlink", f"{snaps} is a symlink (never followed)")
    if not stat.S_ISDIR(sst.st_mode):
        raise Refused("own_dir_not_directory", f"{snaps} is not a directory")
    if sst.st_uid != uid:
        raise Refused("own_dir_owner", f"{snaps} is owned by uid {sst.st_uid}, expected viz's "
                      f"uid {uid}")
    if stat.S_IMODE(sst.st_mode) != 0o700:
        raise Refused("own_dir_mode", f"{snaps} has mode {oct(stat.S_IMODE(sst.st_mode))}, "
                      "expected 0o700")
    return snaps, sst


def open_own(home, *, uid=None, now=None) -> Snapshot:
    """Open `<home>/snapshots/own.db` for the seat viz runs as. Raises NotPublished when the seat
    has no own file, Refused (named) when it has one that fails a check."""
    uid = viz_uid() if uid is None else uid
    now = now or _utcnow()
    home = os.fspath(home)
    snaps, sst = _own_dir_checks(home, uid)
    return _open_checked(os.path.join(snaps, _views.OWN_FILE), snaps, sst.st_uid, _OWN_REASONS, "own",
                         now=now, want_uid=uid, want_mode=0o600)


# --- the pages, by view -----------------------------------------------------------------------

NARROW_MSG = "not available from a narrow snapshot"
SHARED_MSG = "not available in a shared view"

_PAGE_VIEWS = {
    "agents": {"own", "full", "narrow"},
    "health": {"own", "full", "narrow"},
    "health_v2": {"own", "full", "narrow"},
    "calibration": {"own", "full", "narrow"},
    "stats": {"own", "full", "narrow"},
    "graph": {"own", "full"},
    "search": {"own", "full"},
    "moments": {"own"},
}


UNREADABLE = "snapshot_unreadable"
_LOG = logging.getLogger(__name__)


def unreadable_state(snapshot, page: str, exc=None) -> dict:
    """The ONE state a page carries when a read raises sqlite3.Error on a file that passed every
    reader check (a table or column gone after publish, a version this viz cannot read): `error`
    is "unavailable: snapshot of version N cannot be read by this viz" with N the file's own
    schema version, `unavailable` the token `snapshot_unreadable`, and `detail` names the page and
    the snapshot's view. The SQLite text is NEVER put in the payload (it can carry names out of the
    file, and its remedy text was wrong for a snapshot); it goes to the server log.

    Two "not available" answers are designed states and never come here: a file with no
    `stats_state` table (the stats page; the previous accepted schema version of each view has no
    stats tables) and a file with no `health_trend` table (the live health tile, which answers for
    one optional number, not for the file). Each table is looked up by name BEFORE any read, so its
    absence is answered "not available from this snapshot" and the file is not called unreadable."""
    n = getattr(snapshot, "schema_version", None)
    view = getattr(snapshot, "view", None)
    if exc is not None:
        _LOG.warning("%s page: the %s snapshot (schema version %s) cannot be read: %s: %s",
                     page, view, n, type(exc).__name__, exc)
    return {"error": f"unavailable: snapshot of version {n} cannot be read by this viz",
            "unavailable": UNREADABLE,
            "detail": f"{page} page, {view} view, schema version {n}"}


def not_available(page: str, view: str) -> "str | None":
    """None when `page` can be built from a `view` file, else the sentence the page shows."""
    if view in _PAGE_VIEWS[page]:
        return None
    return SHARED_MSG if view == _views.FULL_VIEW else NARROW_MSG


def own_off_message(plan) -> str:
    """The graph and moments pages' sentence when the own view is switched off, in words,
    naming the setting."""
    state = plan.own_state
    words = {
        "off_enabled_false": "snapshot_publish.enabled is false",
        "off_own_view_false": "snapshot_publish.own_view is false",
        "off_config_invalid": "its config is invalid",
        "off_non_local_fs": "its home is not on a local filesystem",
        "off_isolation_refused": "the own directory failed its isolation check",
    }.get(state, state)
    text = f"this seat does not publish its own view ({words})"
    if plan.off_reason:
        text += f": {plan.off_reason}"
    return text


@dataclass
class Resolved:
    """What a page reads for one seat: an open snapshot or a named reason, plus the notes the
    page must show beside it. A context manager closing the snapshot."""
    snapshot: "Snapshot | None"
    reason: "str | None" = None
    notes: list = field(default_factory=list)
    own_refusal: "Refused | None" = None
    detail: str = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        if self.snapshot is not None:
            self.snapshot.close()

    @property
    def unavailable(self) -> "str | None":
        return None if self.snapshot is not None else f"unavailable: {self.reason}"


def resolve_seat(root, name, *, is_own=False, home=None, uid=None, now=None,
                 plan=None) -> Resolved:
    """The own seat: its own view if it passes; present-but-refused is named and any shared view
    is labelled as in place of it; absent with an `off_*` plan says so in words. Any other seat:
    its shared file, or the named reason."""
    own_refusal = None
    notes: list = []
    if is_own and home is not None:
        try:
            return Resolved(open_own(home, uid=uid, now=now))
        except NotPublished:
            try:
                plan = plan or _views.plan_from_home(home)
            except Exception:
                # Not "not published yet": that is a claim about the seat, and the plan that
                # would say whether it publishes could not be read. The exception's text stays
                # off the page (it can carry text out of the seat's config).
                notes.append("this seat's own view is not shown: its publish plan could not be "
                             "read, so whether it publishes an own view is not known")
            else:
                if plan is not None and plan.own_state.startswith("off_"):
                    notes.append(own_off_message(plan))
                else:
                    notes.append("this seat's own view is not published yet")
        except Refused as exc:
            own_refusal = exc
    shared_refusal = None
    if root:
        try:
            snap = open_shared(root, name, uid=uid, now=now)
        except Refused as exc:
            shared_refusal = exc
        else:
            if own_refusal is not None:
                notes.append(f"shown in place of the refused own view ({own_refusal.reason}: "
                             f"{own_refusal.detail})")
            return Resolved(snap, None, notes, own_refusal)
    else:
        shared_refusal = Refused("no_snapshot_root", "no --snapshot-root was given")
    if own_refusal is not None:
        reason = f"own view refused ({own_refusal.reason})"
        detail = own_refusal.detail
        if shared_refusal.reason not in ("seat_dir_missing", "no_snapshot_root"):
            detail += f"; shared file: {shared_refusal.reason}: {shared_refusal.detail}"
    else:
        reason, detail = shared_refusal.reason, shared_refusal.detail
    return Resolved(None, reason, notes, own_refusal, detail)
