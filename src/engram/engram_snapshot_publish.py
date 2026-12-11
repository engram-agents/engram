"""The snapshot publish primitive (engram#5100, slice 1).

The viz dashboard must stop reading other seats' live stores. A seat's owner publishes a
snapshot file into a directory only the owner can write and only one reader group can read.
This module is the publish step and nothing else: the config opt-in, the destination checks
and the exact write order. It has no trigger, is wired into nothing, and does not decide
what the snapshot holds: a caller-supplied `writer(staged_path)` produces the file.

Stdlib only (plus engram_regular_io for the config read). Every function returns a result
and never raises into a caller, except for a programming error (a non-callable writer).

Rules:
  * Opt-in. `config["snapshot_publish"]` in the seat's own config.json; absent, or `enabled`
    absent or false, is "disabled", not an error. `enabled` must be a real JSON bool.
  * The destination is checked at EVERY publish, in this order, the first failure is the
    reason: enabled; directory exists; is not a symlink (never followed); is a directory;
    is owned by the effective uid; the reader group exists; the directory's group is that
    group; the directory's mode is exactly 0750 or 2750 (no other bit, no group write); an
    existing `latest.db` is a regular file owned by the effective uid.
  * Write order: check, sweep stale staged files, stage a 0600 file in the directory
    (keeping the inode mkstemp made, and mkstemp's descriptor OPEN until after the rename, so
    no substitute can be given that inode number), run the writer, refuse any
    -wal/-shm/-journal sidecar, lstat the staged path (it must still be that same inode, a regular file, single-linked
    and non-empty), reopen it and compare the inode again, fsync, fstat and check the group
    (while the file is still 0600: on Linux a directory without setgid gives the file the
    process's group), fchmod 0640, fstat (mode must be 0640), fsync, os.replace onto
    `latest.db`, fsync the directory. The ORDER fsync, group check, fchmod, mode check,
    fsync, replace is part of the contract. The file is never readable by the group before
    its content is complete and synced, and never at all if its group is wrong.
  * Every refusal after staging removes the staged file and its sidecars and leaves
    `latest.db` untouched. Removal is a plain unlink that swallows OSError: a FIFO or symlink
    left at the staged path is unlinked (never opened or followed); a directory left there
    makes unlink raise, which is swallowed, and the directory stays (no recursive removal).
  * `sweep_stale_staged` removes only old, own, REGULAR files named
    `.latest.db.*.publish-tmp`; a symlink with such a name is never followed or removed.

One write order, three parameters (engram#5100 slice 5). The seat's own view (`own.db`, see
engram_snapshot_views) goes through THIS write order, not a second copy of it. A `DestSpec` carries
the three things that differ: the directory mode (own: exactly 0700, shared: 0750 or 2750), the
file mode (own: 0600, shared: 0640) and whether the reader group is checked (own: never; a config
that hands the own spec a group refuses `own_not_isolated`). The destination file name goes with
the spec (`own.db` or `latest.db`) and so does the staged-file name. Every refusal keeps its name.
"""

from __future__ import annotations

import dataclasses
import grp
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass

from engram_regular_io import read_regular_text

REASONS = frozenset({
    "disabled", "config_unreadable", "config_invalid", "dir_missing", "dir_symlink",
    "dir_not_directory", "dir_wrong_owner", "group_unknown", "dir_wrong_group",
    "dir_wrong_mode", "dest_not_regular", "dest_wrong_owner",
    "stage_failed", "writer_failed", "sidecar_present", "staged_not_regular", "staged_replaced", "staged_empty",
    "staged_wrong_group", "staged_wrong_mode", "fsync_failed", "replace_failed", "published", "checked",
    "view_not_narrow", "own_not_isolated",
})

DEST_NAME = "latest.db"
ALLOWED_DIR_MODES = (0o750, 0o2750)
STAGED_MODE = 0o640
_VIEWS = ("narrow", "full")
_INTERVAL_MIN, _INTERVAL_MAX, _INTERVAL_DEFAULT = 15, 1440, 60
_STAGED_RE = re.compile(r"^\.latest\.db\..+\.publish-tmp$")
_SIDECARS = ("-wal", "-shm", "-journal")


@dataclass(frozen=True)
class DestSpec:
    """The three parameters of the one write order, plus the destination's name."""
    dest_name: str = DEST_NAME
    dir_modes: tuple = ALLOWED_DIR_MODES
    file_mode: int = STAGED_MODE
    check_group: bool = True


SHARED_DEST = DestSpec()
OWN_DEST = DestSpec(dest_name="own.db", dir_modes=(0o700,), file_mode=0o600, check_group=False)


def _staged_re(dest_name: str):
    if dest_name == DEST_NAME:
        return _STAGED_RE
    return re.compile(r"^\." + re.escape(dest_name) + r"\..+\.publish-tmp$")


@dataclass(frozen=True)
class PublishConfig:
    enabled: bool
    dir: str | None = None
    reader_group: str | None = None
    view: str = "narrow"
    interval_minutes: int = _INTERVAL_DEFAULT
    # engram#5100 slice 5: what the block said about the own view (the switch table is decided in
    # engram_snapshot_views.plan_from_home, from these facts)
    # (compare=False: they are facts about the block, not parameters of a publish)
    block_present: bool = dataclasses.field(default=False, compare=False)
    enabled_explicit: "bool | None" = dataclasses.field(default=None, compare=False)
    own_view: "bool | None" = dataclasses.field(default=None, compare=False)
    own_dir: "str | None" = dataclasses.field(default=None, compare=False)
    own_reader_group: "str | None" = dataclasses.field(default=None, compare=False)


@dataclass(frozen=True)
class PublishResult:
    ok: bool
    reason: str
    detail: str
    path: str | None = None


def _refuse(reason: str, detail: str) -> PublishResult:
    return PublishResult(False, reason, detail, None)


def _type_name(value) -> str:
    return type(value).__name__


# --- config -------------------------------------------------------------------------------


def read_publish_config(config_path):
    """(PublishConfig, None) or (None, refusal). Missing file or block is disabled."""
    disabled = PublishConfig(enabled=False, dir=None, reader_group=None, view="narrow",
                             interval_minutes=_INTERVAL_DEFAULT)
    try:
        text = read_regular_text(os.fspath(config_path))
    except FileNotFoundError:
        return disabled, None
    except (OSError, ValueError, TypeError) as exc:
        return None, _refuse("config_unreadable",
                             f"cannot read {config_path}: {_type_name(exc)}: {exc}")
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, _refuse("config_unreadable",
                             f"{config_path} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        return None, _refuse("config_unreadable",
                             f"{config_path} holds a JSON {_type_name(data)}, expected an object")
    if "snapshot_publish" not in data:
        return disabled, None
    blk = data["snapshot_publish"]
    if not isinstance(blk, dict):
        return None, _refuse("config_invalid",
                             f"snapshot_publish is a {_type_name(blk)}, expected an object")
    own_view = blk.get("own_view")
    if "own_view" in blk and not isinstance(own_view, bool):
        return None, _refuse("config_invalid",
                             f"snapshot_publish.own_view is a {_type_name(own_view)}, "
                             "expected a JSON bool (true or false)")
    seen = dict(block_present=True, own_view=own_view, own_dir=blk.get("own_dir"),
                own_reader_group=blk.get("own_reader_group"))
    if "enabled" not in blk:
        return dataclasses.replace(disabled, **seen), None
    enabled = blk["enabled"]
    if not isinstance(enabled, bool):
        return None, _refuse("config_invalid",
                             f"snapshot_publish.enabled is a {_type_name(enabled)}, "
                             "expected a JSON bool (true or false)")
    seen["enabled_explicit"] = enabled
    if not enabled:
        return dataclasses.replace(disabled, **seen), None

    d = blk.get("dir")
    if not isinstance(d, str) or not d or not os.path.isabs(d):
        return None, _refuse("config_invalid",
                             f"snapshot_publish.dir is {d!r}, expected an absolute path string")
    if ".." in d.split(os.sep):
        return None, _refuse("config_invalid",
                             f"snapshot_publish.dir {d!r} has a '..' component, expected none")
    group = blk.get("reader_group")
    if not isinstance(group, str) or not group:
        return None, _refuse("config_invalid",
                             f"snapshot_publish.reader_group is {group!r}, "
                             "expected a non-empty group name")
    view = blk.get("view", "narrow")
    if not isinstance(view, str) or view not in _VIEWS:
        return None, _refuse("config_invalid",
                             f"snapshot_publish.view is {view!r}, expected one of {list(_VIEWS)}")
    interval = blk.get("interval_minutes", _INTERVAL_DEFAULT)
    if (type(interval) is not int
            or not _INTERVAL_MIN <= interval <= _INTERVAL_MAX):
        return None, _refuse("config_invalid",
                             f"snapshot_publish.interval_minutes is {interval!r}, expected an "
                             f"int from {_INTERVAL_MIN} to {_INTERVAL_MAX}")
    return PublishConfig(enabled=True, dir=d, reader_group=group, view=view,
                         interval_minutes=interval, **seen), None


# --- destination --------------------------------------------------------------------------


def _group_label(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except (KeyError, OverflowError, ValueError):
        return f"gid {gid}"


def check_destination(cfg: PublishConfig, spec: DestSpec = SHARED_DEST) -> PublishResult:
    """The nine ordered destination checks; ok with reason "checked" when all pass. With a spec
    that has no group check (the own view) the two group checks are skipped, and a config that
    names a reader group for it refuses `own_not_isolated` before anything else."""
    if not cfg.enabled:
        return _refuse("disabled", "snapshot_publish is not enabled")
    if not spec.check_group and cfg.reader_group:
        return _refuse("own_not_isolated",
                       f"{spec.dest_name} never carries a reader group, got "
                       f"{cfg.reader_group!r}")
    d = cfg.dir
    if not isinstance(d, str) or not d:
        return _refuse("dir_missing", f"no publish directory configured (dir={d!r})")
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        return _refuse("dir_missing", f"{d} does not exist, expected a directory")
    except OSError as exc:
        return _refuse("dir_missing", f"cannot stat {d}: {_type_name(exc)}: {exc}")
    if stat.S_ISLNK(st.st_mode):
        return _refuse("dir_symlink", f"{d} is a symlink, expected a real directory "
                       "(never followed)")
    if not stat.S_ISDIR(st.st_mode):
        return _refuse("dir_not_directory",
                       f"{d} is not a directory (mode {oct(st.st_mode)}), expected a directory")
    euid = os.geteuid()
    if st.st_uid != euid:
        return _refuse("dir_wrong_owner",
                       f"{d} is owned by uid {st.st_uid}, expected uid {euid}")
    if spec.check_group:
        try:
            want_gid = grp.getgrnam(cfg.reader_group).gr_gid
        except (KeyError, TypeError, ValueError):
            return _refuse("group_unknown",
                           f"reader group {cfg.reader_group!r} does not exist on this host")
        if st.st_gid != want_gid:
            return _refuse("dir_wrong_group",
                           f"{d} has group {_group_label(st.st_gid)}, "
                           f"expected group {cfg.reader_group}")
    mode = stat.S_IMODE(st.st_mode)
    if mode not in spec.dir_modes:
        return _refuse("dir_wrong_mode",
                       f"{d} has mode {oct(mode)}, expected one of "
                       f"{[oct(m) for m in spec.dir_modes]}")
    dest = os.path.join(d, spec.dest_name)
    try:
        dst = os.lstat(dest)
    except FileNotFoundError:
        dst = None
    except OSError as exc:
        return _refuse("dest_not_regular", f"cannot stat {dest}: {_type_name(exc)}: {exc}")
    if dst is not None:
        if not stat.S_ISREG(dst.st_mode):
            return _refuse("dest_not_regular",
                           f"{dest} is not a regular file (mode {oct(dst.st_mode)}), "
                           "expected a regular file or nothing")
        if dst.st_uid != euid:
            return _refuse("dest_wrong_owner",
                           f"{dest} is owned by uid {dst.st_uid}, expected uid {euid}")
    return PublishResult(True, "checked", f"{d} passes every destination check", None)


# --- publish ------------------------------------------------------------------------------


def _remove_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _fail_staged(staged: str, reason: str, detail: str) -> PublishResult:
    """Refuse after staging: remove the staged file and any sidecars; dest is untouched."""
    _remove_quiet(staged)
    for suffix in _SIDECARS:
        _remove_quiet(staged + suffix)
    return _refuse(reason, detail)


def publish(cfg: PublishConfig, writer, spec: DestSpec = SHARED_DEST) -> PublishResult:
    """Publish one snapshot: see the module docstring for the order."""
    if not callable(writer):
        raise TypeError(f"writer must be callable, got {_type_name(writer)}")
    checked = check_destination(cfg, spec)
    if not checked.ok:
        return checked
    d = cfg.dir
    dest = os.path.join(d, spec.dest_name)
    sweep_stale_staged(d, dest_name=spec.dest_name)

    try:
        pin, staged = tempfile.mkstemp(dir=d, prefix=f".{spec.dest_name}.",
                                       suffix=".publish-tmp")
    except OSError as exc:
        return _refuse("stage_failed",
                       f"could not create the staged file in {d}: {_type_name(exc)}: {exc}")
    # `pin` stays open until after the rename (closed in the finally below, on every path).
    # An open descriptor keeps the inode alive, so no file made at the staged path meanwhile
    # can be given its number: the identity compares below hold on any filesystem.
    try:
        try:
            mk = os.fstat(pin)
        except OSError as exc:
            _remove_quiet(staged)
            return _refuse("stage_failed",
                           f"could not stat the staged file in {d}: {_type_name(exc)}: {exc}")
        return _publish_staged(cfg, writer, d, dest, staged, (mk.st_dev, mk.st_ino), spec)
    finally:
        try:
            os.close(pin)
        except OSError:
            pass


def _publish_staged(cfg, writer, d, dest, staged, made, spec=SHARED_DEST) -> PublishResult:
    """Everything after staging. The caller holds a descriptor on `made` until this returns."""
    try:
        writer(staged)
    except Exception as exc:  # the caller's writer: any failure is a refusal, not a crash
        return _fail_staged(staged, "writer_failed",
                            f"writer raised {_type_name(exc)}: {exc}")

    present = [staged + s for s in _SIDECARS if os.path.lexists(staged + s)]
    if present:
        return _fail_staged(staged, "sidecar_present",
                            f"writer left {[os.path.basename(p) for p in present]} beside the "
                            "staged file, expected a single self-contained file")

    # The path must still be the very file mkstemp made: lstat (never following) BEFORE any
    # open, so a FIFO left there cannot block the open and a symlink is never followed.
    try:
        lst = os.lstat(staged)
    except FileNotFoundError:
        return _fail_staged(staged, "staged_not_regular",
                            "the staged file is gone after the writer, expected a regular file")
    except OSError as exc:
        return _fail_staged(staged, "staged_not_regular",
                            f"cannot stat the staged file: {_type_name(exc)}: {exc}")
    if not stat.S_ISREG(lst.st_mode):
        return _fail_staged(staged, "staged_not_regular",
                            f"the staged path is not a regular file (mode {oct(lst.st_mode)}), "
                            "expected the regular file created for it")
    if (lst.st_dev, lst.st_ino) != made:
        return _fail_staged(staged, "staged_replaced",
                            "the staged path is not the file created for it (the writer "
                            "replaced it), expected the original inode")
    if lst.st_nlink != 1:
        return _fail_staged(staged, "staged_replaced",
                            f"the staged file has {lst.st_nlink} links, expected exactly 1")
    if lst.st_size == 0:
        return _fail_staged(staged, "staged_empty",
                            "the writer left the staged file empty, expected a snapshot")

    try:
        # O_NOFOLLOW exists wherever this module can import (grp is POSIX-only).
        fd = os.open(staged, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as exc:
        return _fail_staged(staged, "fsync_failed",
                            f"cannot reopen the staged file: {_type_name(exc)}: {exc}")
    try:
        try:
            opened = os.fstat(fd)
        except OSError as exc:
            return _fail_staged(staged, "fsync_failed",
                                f"cannot stat the reopened staged file: "
                                f"{_type_name(exc)}: {exc}")
        if (opened.st_dev, opened.st_ino) != made:  # closes the lstat -> open race
            return _fail_staged(staged, "staged_replaced",
                                "the staged path changed between the check and the reopen, "
                                "expected the original inode")
        try:
            os.fsync(fd)
        except OSError as exc:
            return _fail_staged(staged, "fsync_failed",
                                f"first fsync failed: {_type_name(exc)}: {exc}")
        # the group is checked while the file is still 0600: a wrong group never sees 0640
        if spec.check_group:
            try:
                st = os.fstat(fd)
            except OSError as exc:
                return _fail_staged(staged, "staged_wrong_group",
                                    f"fstat of the staged file failed: {_type_name(exc)}: {exc}")
            try:
                want_gid = grp.getgrnam(cfg.reader_group).gr_gid
            except (KeyError, TypeError, ValueError):
                want_gid = None  # the group vanished since the check: refuse below
            if st.st_gid != want_gid:
                return _fail_staged(staged, "staged_wrong_group",
                                    f"staged file has group {_group_label(st.st_gid)}, expected "
                                    f"group {cfg.reader_group} (a directory without setgid gives "
                                    "the file the process's group)")
        try:
            os.fchmod(fd, spec.file_mode)
            st = os.fstat(fd)
        except OSError as exc:
            return _fail_staged(staged, "staged_wrong_mode",
                                f"fchmod/fstat of the staged file failed: "
                                f"{_type_name(exc)}: {exc}")
        got_mode = stat.S_IMODE(st.st_mode)
        if got_mode != spec.file_mode:
            return _fail_staged(staged, "staged_wrong_mode",
                                f"staged file has mode {oct(got_mode)}, "
                                f"expected {oct(spec.file_mode)}")
        try:
            os.fsync(fd)
        except OSError as exc:
            return _fail_staged(staged, "fsync_failed",
                                f"second fsync failed: {_type_name(exc)}: {exc}")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        os.replace(staged, dest)
    except OSError as exc:
        return _fail_staged(staged, "replace_failed",
                            f"replace onto {dest} failed: {_type_name(exc)}: {exc}")

    detail = f"published {dest}"
    try:
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        detail += f" (directory fsync failed after the rename: {_type_name(exc)}: {exc})"
    return PublishResult(True, "published", detail, dest)


# --- sweep --------------------------------------------------------------------------------


def sweep_stale_staged(dir_path: str, older_than_s: float = 3600,
                       dest_name: str = DEST_NAME) -> list[str]:
    """Remove old staged files left by a crashed publish; return the names removed."""
    removed: list[str] = []
    staged_re = _staged_re(dest_name)
    try:
        dst = os.lstat(dir_path)  # never list through a symlinked directory
        if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
            return removed
        names = os.listdir(dir_path)
        euid = os.geteuid()
        now = time.time()
    except Exception:
        return removed
    for name in names:
        try:
            if not staged_re.match(name):
                continue
            p = os.path.join(dir_path, name)
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != euid:
                continue
            if now - st.st_mtime <= older_than_s:
                continue
            os.unlink(p)
            removed.append(name)
        except Exception:
            continue
    return removed
