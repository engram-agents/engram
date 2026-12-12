"""engram#5100 slice 1: the snapshot publish primitive (`engram_snapshot_publish`).

Contract (cells written before the implementation; each was seen red against a stub):

C1  `read_publish_config(config.json path)`: the `snapshot_publish` block is opt-in.
    Missing file / absent block / `enabled` absent or false -> disabled defaults, no error.
    Unreadable or non-JSON file -> config_unreadable. `enabled` not a JSON bool, or (when
    enabled) a bad `dir` / `reader_group` / `view` / `interval_minutes` -> config_invalid,
    the detail naming the field.
C2  `check_destination(cfg)`: nine ordered checks, the first failing one is the reason
    (disabled, dir_missing, dir_symlink, dir_not_directory, dir_wrong_owner, group_unknown,
    dir_wrong_group, dir_wrong_mode, dest_not_regular / dest_wrong_owner), else `checked`.
C3  `publish(cfg, writer)`: check, sweep, stage 0600, writer, sidecar refusal, staged-file
    identity checks, fsync, fstat (group, still 0600), fchmod 0640, fstat (mode), fsync, replace,
    directory fsync. The call ORDER is part of
    the contract. Every refusal after staging leaves no staged file and the destination
    byte-identical.
C4  `sweep_stale_staged`: only old, own, regular files named `.latest.db.*.publish-tmp`;
    never follows a symlink; never raises.

Tests use tmp_path only; the reader group is the process's own effective group so no admin
rights are needed on macOS or Linux. A wrong OWNER cannot be built without root, so those two
cells monkeypatch os.geteuid.
"""

from __future__ import annotations

import ast
import grp
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

import pytest

import engram_snapshot_publish as sp
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

MODULE_SRC = Path(sp.__file__)
MY_GROUP = grp.getgrgid(os.getegid()).gr_name
CALLER_REASONS = frozenset({"view_not_narrow"})  # refusals made by a caller, not by publish()


# --- helpers ------------------------------------------------------------------------------


def _mkdir(tmp_path, name="pub", mode=0o750):
    d = tmp_path / name
    os.mkdir(d)
    os.chown(d, -1, os.getegid())
    os.chmod(d, mode)
    return str(d)


def _cfg(d, **kw):
    base = dict(enabled=True, dir=d, reader_group=MY_GROUP, view="narrow", interval_minutes=60)
    base.update(kw)
    return sp.PublishConfig(**base)


def _writer(path):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=DELETE")
    con.execute("CREATE TABLE t (v TEXT)")
    con.execute("INSERT INTO t VALUES ('row-one')")
    con.commit()
    con.close()


def _seed_dest(d, payload=b"previous snapshot bytes"):
    p = os.path.join(d, "latest.db")
    with open(p, "wb") as f:
        f.write(payload)
    os.chmod(p, 0o640)
    return p, payload


def _staged(d):
    return [n for n in os.listdir(d) if re.match(r"^\.latest\.db\..+\.publish-tmp", n)]


def _assert_refused_clean(res, reason, d, dest=None, payload=None):
    assert res.ok is False
    assert res.reason == reason, res
    assert res.reason in sp.REASONS
    assert _staged(d) == []
    assert [n for n in os.listdir(d) if n != "latest.db"] == []
    if dest is not None:
        with open(dest, "rb") as f:
            assert f.read() == payload


def _write_config(tmp_path, obj, raw=None):
    p = tmp_path / "config.json"
    p.write_text(raw if raw is not None else json.dumps(obj))
    return str(p)


def _block(tmp_path, **kw):
    blk = dict(enabled=True, dir=str(tmp_path / "pub"), reader_group="engram-viz")
    blk.update(kw)
    return {"snapshot_publish": blk}


# --- C1 config ----------------------------------------------------------------------------

_DISABLED = sp.PublishConfig(enabled=False, dir=None, reader_group=None, view="narrow",
                             interval_minutes=60)


def test_c1_file_absent_is_disabled(tmp_path):
    cfg, err = sp.read_publish_config(str(tmp_path / "nope.json"))
    assert err is None
    assert cfg == _DISABLED


def test_c1_block_absent_is_disabled(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, {"other": 1}))
    assert err is None and cfg == _DISABLED


def test_c1_enabled_absent_is_disabled(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, {"snapshot_publish": {"dir": "/x"}}))
    assert err is None and cfg == _DISABLED


def test_c1_enabled_false_ignores_other_fields(tmp_path):
    obj = {"snapshot_publish": {"enabled": False, "dir": "relative", "interval_minutes": 1}}
    cfg, err = sp.read_publish_config(_write_config(tmp_path, obj))
    assert err is None and cfg.enabled is False


def test_c1_enabled_string_true_is_invalid_naming_enabled(tmp_path):
    cfg, err = sp.read_publish_config(
        _write_config(tmp_path, _block(tmp_path, enabled="true")))
    assert cfg is None
    assert err.ok is False and err.reason == "config_invalid"
    assert "enabled" in err.detail and "str" in err.detail


@pytest.mark.parametrize("bad", [1, 0, None, [], {}])
def test_c1_enabled_non_bool_is_invalid(tmp_path, bad):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path, enabled=bad)))
    assert cfg is None and err.reason == "config_invalid" and "enabled" in err.detail


@pytest.mark.parametrize("bad", ["relative/dir", "pub", "", None, 5, "/a/../b", "/a/b/.."])
def test_c1_bad_dir_is_invalid_naming_dir(tmp_path, bad):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path, dir=bad)))
    assert cfg is None and err.reason == "config_invalid" and "dir" in err.detail


def test_c1_dir_with_dotdot_substring_in_name_is_fine(tmp_path):
    d = str(tmp_path / "a..b")
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path, dir=d)))
    assert err is None and cfg.dir == d


@pytest.mark.parametrize("bad", ["", None, 5, ["engram-viz"]])
def test_c1_bad_reader_group_is_invalid(tmp_path, bad):
    cfg, err = sp.read_publish_config(
        _write_config(tmp_path, _block(tmp_path, reader_group=bad)))
    assert cfg is None and err.reason == "config_invalid" and "reader_group" in err.detail


def test_c1_reader_group_absent_is_invalid(tmp_path):
    blk = _block(tmp_path)
    del blk["snapshot_publish"]["reader_group"]
    cfg, err = sp.read_publish_config(_write_config(tmp_path, blk))
    assert cfg is None and err.reason == "config_invalid" and "reader_group" in err.detail


@pytest.mark.parametrize("bad", ["everything", "", None, 1])
def test_c1_bad_view_is_invalid(tmp_path, bad):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path, view=bad)))
    assert cfg is None and err.reason == "config_invalid" and "view" in err.detail


@pytest.mark.parametrize("bad", [5, 14, 1441, True, False, "60", 60.0, 60.5, None, -1])
def test_c1_bad_interval_is_invalid(tmp_path, bad):
    cfg, err = sp.read_publish_config(
        _write_config(tmp_path, _block(tmp_path, interval_minutes=bad)))
    assert cfg is None and err.reason == "config_invalid"
    assert "interval_minutes" in err.detail


@pytest.mark.parametrize("ok", [15, 60, 1440])
def test_c1_interval_bounds_accepted(tmp_path, ok):
    cfg, err = sp.read_publish_config(
        _write_config(tmp_path, _block(tmp_path, interval_minutes=ok)))
    assert err is None and cfg.interval_minutes == ok


def test_c1_defaults_when_enabled(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path)))
    assert err is None
    assert cfg == sp.PublishConfig(enabled=True, dir=str(tmp_path / "pub"),
                                   reader_group="engram-viz", view="narrow",
                                   interval_minutes=60)


def test_c1_full_view_accepted(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, _block(tmp_path, view="full")))
    assert err is None and cfg.view == "full"


def test_c1_unreadable_json(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, None, raw="{not json"))
    assert cfg is None and err.ok is False and err.reason == "config_unreadable"


def test_c1_top_level_not_object_is_unreadable(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, ["a"]))
    assert cfg is None and err.reason == "config_unreadable"


def test_c1_block_not_object_is_invalid(tmp_path):
    cfg, err = sp.read_publish_config(_write_config(tmp_path, {"snapshot_publish": True}))
    assert cfg is None and err.reason == "config_invalid" and "snapshot_publish" in err.detail


def test_c1_fifo_config_is_refused_not_blocked(tmp_path):
    p = str(tmp_path / "config.json")
    os.mkfifo(p)
    cfg, err = sp.read_publish_config(p)
    assert cfg is None and err.reason == "config_unreadable"


# --- C2 destination -----------------------------------------------------------------------


def test_c2_disabled(tmp_path):
    res = sp.check_destination(_DISABLED)
    assert res.ok is False and res.reason == "disabled"


def test_c2_dir_missing(tmp_path):
    res = sp.check_destination(_cfg(str(tmp_path / "absent")))
    assert res.ok is False and res.reason == "dir_missing"


def test_c2_dir_symlink_not_followed(tmp_path):
    real = _mkdir(tmp_path, "real")
    link = str(tmp_path / "link")
    os.symlink(real, link)
    res = sp.check_destination(_cfg(link))
    assert res.reason == "dir_symlink" and res.ok is False


def test_c2_dir_is_a_file(tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    res = sp.check_destination(_cfg(str(f)))
    assert res.reason == "dir_not_directory"


def test_c2_wrong_owner(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    res = sp.check_destination(_cfg(d))
    assert res.reason == "dir_wrong_owner"
    assert str(real) in res.detail and str(real + 1) in res.detail


def test_c2_group_unknown(tmp_path):
    d = _mkdir(tmp_path)
    res = sp.check_destination(_cfg(d, reader_group="engram-no-such-group-5100"))
    assert res.reason == "group_unknown"
    assert "engram-no-such-group-5100" in res.detail


def _foreign_group():
    mine = set(os.getgroups()) | {os.getegid()}
    for g in grp.getgrall():
        if g.gr_gid not in mine:
            return g
    return None


def test_c2_wrong_group(tmp_path):
    other = _foreign_group()
    if other is None:
        pytest.skip("no group exists that this process is not in")
    d = _mkdir(tmp_path)
    res = sp.check_destination(_cfg(d, reader_group=other.gr_name))
    assert res.reason == "dir_wrong_group"
    assert other.gr_name in res.detail and MY_GROUP in res.detail


def test_c2_mode_0755_names_found_mode(tmp_path):
    d = _mkdir(tmp_path, mode=0o755)
    res = sp.check_destination(_cfg(d))
    assert res.reason == "dir_wrong_mode"
    assert "0o755" in res.detail and "0o750" in res.detail


@pytest.mark.parametrize("mode", [0o770, 0o700, 0o751, 0o757, 0o710, 0o550, 0o640])
def test_c2_other_modes_refused(tmp_path, mode):
    d = _mkdir(tmp_path, mode=mode)
    res = sp.check_destination(_cfg(d))
    assert res.reason == "dir_wrong_mode", (oct(mode), res)


@pytest.mark.parametrize("mode", [0o750, 0o2750])
def test_c2_accepted_modes(tmp_path, mode):
    d = _mkdir(tmp_path, mode=mode)
    res = sp.check_destination(_cfg(d))
    assert res.ok is True and res.reason == "checked", res


def test_c2_dest_symlink_refused(tmp_path):
    d = _mkdir(tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("x")
    os.symlink(str(target), os.path.join(d, "latest.db"))
    res = sp.check_destination(_cfg(d))
    assert res.reason == "dest_not_regular"


def test_c2_dest_directory_refused(tmp_path):
    d = _mkdir(tmp_path)
    os.mkdir(os.path.join(d, "latest.db"))
    assert sp.check_destination(_cfg(d)).reason == "dest_not_regular"


def test_c2_dest_wrong_owner(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    _seed_dest(d)
    real = os.geteuid()
    assert sp.check_destination(_cfg(d)).reason == "checked"
    real_lstat = os.lstat

    # only the file reports a foreign owner; the directory's owner check still passes

    def lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if str(p).endswith("latest.db"):
            lst = list(st)
            lst[4] = real + 1
            return os.stat_result(lst)
        return st

    monkeypatch.setattr(os, "lstat", lstat)
    res = sp.check_destination(_cfg(d))
    assert res.reason == "dest_wrong_owner"


def test_c2_checked_when_dest_absent_or_regular(tmp_path):
    d = _mkdir(tmp_path)
    assert sp.check_destination(_cfg(d)).reason == "checked"
    _seed_dest(d)
    assert sp.check_destination(_cfg(d)).reason == "checked"


def test_c2_order_dir_checks_before_group_lookup(tmp_path):
    # a symlinked dir with an unknown group reports the dir problem first
    real = _mkdir(tmp_path, "real")
    link = str(tmp_path / "link")
    os.symlink(real, link)
    res = sp.check_destination(_cfg(link, reader_group="engram-no-such-group-5100"))
    assert res.reason == "dir_symlink"


# --- C3 publish ---------------------------------------------------------------------------


def test_c3_happy_path(tmp_path):
    d = _mkdir(tmp_path)
    res = sp.publish(_cfg(d), _writer)
    dest = os.path.join(d, "latest.db")
    assert res.ok is True and res.reason == "published" and res.path == dest
    st = os.stat(dest)
    assert stat.S_IMODE(st.st_mode) == 0o640
    assert st.st_gid == grp.getgrnam(MY_GROUP).gr_gid
    con = sqlite3.connect(dest)
    try:
        assert con.execute("SELECT v FROM t").fetchall() == [("row-one",)]
    finally:
        con.close()
    assert os.listdir(d) == ["latest.db"]


def test_c3_second_publish_replaces(tmp_path):
    d = _mkdir(tmp_path)
    assert sp.publish(_cfg(d), _writer).ok
    assert sp.publish(_cfg(d), _writer).ok
    assert os.listdir(d) == ["latest.db"]


def test_c3_staged_is_0600_while_writer_runs(tmp_path):
    d = _mkdir(tmp_path)
    seen = {}

    def w(path):
        seen["mode"] = stat.S_IMODE(os.stat(path).st_mode)
        seen["dir"] = os.path.dirname(path)
        seen["name"] = os.path.basename(path)
        _writer(path)

    assert sp.publish(_cfg(d), w).ok
    assert seen["mode"] == 0o600
    assert seen["dir"] == d
    assert re.match(r"^\.latest\.db\..+\.publish-tmp$", seen["name"])


def test_c3_call_order_fsync_group_fchmod_mode_fsync_replace(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    calls = []
    r_fsync, r_fchmod, r_replace, r_fstat = os.fsync, os.fchmod, os.replace, os.fstat

    def fsync(fd):
        calls.append("fsync")
        return r_fsync(fd)

    def fchmod(fd, mode):
        calls.append(("fchmod", mode))
        return r_fchmod(fd, mode)

    def replace(a, b):
        calls.append("replace")
        return r_replace(a, b)

    def fstat(fd):
        calls.append("fstat")
        return r_fstat(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "fchmod", fchmod)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "fstat", fstat)
    assert sp.publish(_cfg(d), _writer).ok
    # fstat (inode kept at mkstemp), fstat (inode compared after the reopen), fsync, fstat
    # (group, file still 0600), fchmod 0640, fstat (mode), fsync, replace, then the directory
    # fsync after the rename. The whole sequence is strict: no fchmod anywhere earlier.
    assert calls == ["fstat", "fstat", "fsync", "fstat", ("fchmod", 0o640), "fstat", "fsync",
                     "replace", "fsync"]


def test_c3_writer_raises(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def boom(path):
        with open(path, "wb") as f:
            f.write(b"partial")
        raise RuntimeError("kaput-5100")

    res = sp.publish(_cfg(d), boom)
    _assert_refused_clean(res, "writer_failed", d, dest, payload)
    assert "RuntimeError" in res.detail and "kaput-5100" in res.detail


def test_c3_non_callable_writer_is_a_programming_error(tmp_path):
    d = _mkdir(tmp_path)
    with pytest.raises(TypeError):
        sp.publish(_cfg(d), None)
    assert os.listdir(d) == []


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_c3_sidecar_refused(tmp_path, suffix):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def w(path):
        _writer(path)
        with open(path + suffix, "wb") as f:
            f.write(b"x")

    res = sp.publish(_cfg(d), w)
    _assert_refused_clean(res, "sidecar_present", d, dest, payload)


def test_c3_staged_wrong_group(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    real_fstat = os.fstat

    def fstat(fd):
        st = real_fstat(fd)
        if stat.S_ISREG(st.st_mode):
            lst = list(st)
            lst[5] = st.st_gid + 1
            return os.stat_result(lst)
        return st

    chmods = []
    r_fchmod = os.fchmod
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "fchmod", lambda fd, m: (chmods.append(m), r_fchmod(fd, m))[1])
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "staged_wrong_group", d, dest, payload)
    assert chmods == []  # refused while the file was still 0600


def test_c3_staged_wrong_mode(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "staged_wrong_mode", d, dest, payload)


def test_c3_fsync_failure(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def bad(fd):
        raise OSError(5, "disk on fire")

    monkeypatch.setattr(os, "fsync", bad)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "fsync_failed", d, dest, payload)


def test_c3_second_fsync_failure(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    real = os.fsync
    n = {"i": 0}

    def fsync(fd):
        n["i"] += 1
        if n["i"] == 2:
            raise OSError(5, "second fsync fails")
        return real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "fsync_failed", d, dest, payload)


def test_c3_replace_fails(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def bad(a, b):
        raise OSError(13, "no rename for you")

    monkeypatch.setattr(os, "replace", bad)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "replace_failed", d, dest, payload)


def test_c3_directory_fsync_failure_is_logged_but_ok(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    real = os.fsync
    n = {"i": 0}

    def fsync(fd):
        n["i"] += 1
        if n["i"] == 3:
            raise OSError(5, "dir fsync fails")
        return real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    res = sp.publish(_cfg(d), _writer)
    assert res.ok is True and res.reason == "published"
    assert "dir fsync fails" in res.detail
    assert os.path.exists(os.path.join(d, "latest.db"))


def test_c3_check_refusal_writes_nothing(tmp_path):
    d = _mkdir(tmp_path, mode=0o755)
    called = []
    res = sp.publish(_cfg(d), lambda p: called.append(p))
    assert res.ok is False and res.reason == "dir_wrong_mode"
    assert called == []
    assert os.listdir(d) == []


def test_c3_disabled_config_writes_nothing(tmp_path):
    called = []
    res = sp.publish(_DISABLED, lambda p: called.append(p))
    assert res.reason == "disabled" and called == []


def test_c3_publish_sweeps_stale_staged(tmp_path):
    d = _mkdir(tmp_path)
    stale = os.path.join(d, ".latest.db.old123.publish-tmp")
    with open(stale, "wb") as f:
        f.write(b"x")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    assert sp.publish(_cfg(d), _writer).ok
    assert not os.path.exists(stale)


def _open_fds():
    """The set of open descriptor numbers in this process (the listing's own fd is excluded)."""
    names = os.listdir("/dev/fd")
    return {int(n) for n in names if n.isdigit()} - _listing_fds(names)


def _listing_fds(names):
    # os.listdir opens a descriptor for the directory; it is closed by the time it returns, but
    # its number is in `names`. It is not open now, so keep only numbers that fstat succeeds on.
    gone = set()
    for n in names:
        if not n.isdigit():
            continue
        try:
            os.fstat(int(n))
        except OSError:
            gone.add(int(n))
    return gone


def _fds_holding(path):
    """Descriptors in this process open on the very file now at `path` (dev + inode)."""
    st = os.lstat(path)
    held = []
    for fd in _open_fds():
        try:
            fs = os.fstat(fd)
        except OSError:
            continue
        if (fs.st_dev, fs.st_ino) == (st.st_dev, st.st_ino):
            held.append(fd)
    return held


# --- C3 the staged file is the file mkstemp made ------------------------------------------


def _hang_guard(seconds=15):
    import signal

    def boom(signum, frame):
        raise AssertionError("publish hung")

    signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)


def test_c3_writer_does_nothing_is_staged_empty(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    res = sp.publish(_cfg(d), lambda path: None)
    _assert_refused_clean(res, "staged_empty", d, dest, payload)


def test_c3_writer_swaps_in_a_fifo_is_not_regular_and_does_not_hang(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def w(path):
        os.unlink(path)
        os.mkfifo(path)

    _hang_guard()
    try:
        res = sp.publish(_cfg(d), w)
    finally:
        import signal
        signal.alarm(0)
    _assert_refused_clean(res, "staged_not_regular", d, dest, payload)


def test_c3_writer_renames_its_own_file_over_staged_is_replaced(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def w(path):
        own = path + ".own"
        with open(own, "wb") as f:
            f.write(b"writer's own bytes")
        os.chmod(own, 0o644)
        os.rename(own, path)

    res = sp.publish(_cfg(d), w)
    _assert_refused_clean(res, "staged_replaced", d, dest, payload)


def test_c3_writer_adds_a_hard_link_is_replaced(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    extra = []

    def w(path):
        _writer(path)
        os.link(path, path + ".x")
        extra.append(path + ".x")

    res = sp.publish(_cfg(d), w)
    for p in extra:
        if os.path.lexists(p):
            os.unlink(p)
    _assert_refused_clean(res, "staged_replaced", d, dest, payload)


def test_c3_writer_swaps_in_a_symlink_is_not_regular(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    target = tmp_path / "target"
    target.write_bytes(b"target bytes")

    def w(path):
        os.unlink(path)
        os.symlink(str(target), path)

    res = sp.publish(_cfg(d), w)
    _assert_refused_clean(res, "staged_not_regular", d, dest, payload)
    assert target.read_bytes() == b"target bytes"


def test_c3_inode_swap_between_lstat_and_open_is_replaced(tmp_path, monkeypatch):
    # closes the lstat -> open race: the file at the path changes after lstat passed
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    real_open = os.open

    def swapping_open(path, flags, *a, **k):
        if str(path).endswith(".publish-tmp") and not flags & os.O_CREAT:
            os.unlink(path)
            with open(path, "wb") as f:
                f.write(b"someone else's file")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", swapping_open)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "staged_replaced", d, dest, payload)


def test_c3_staged_inode_is_pinned_by_an_open_descriptor_while_the_writer_runs(tmp_path):
    # An open descriptor keeps the inode alive, so no substitute can be given its number.
    # Deterministic on any filesystem: it does not rely on the allocator recycling a number.
    d = _mkdir(tmp_path)
    seen = {}

    def w(path):
        seen["held"] = _fds_holding(path)
        _writer(path)

    assert sp.publish(_cfg(d), w).ok
    assert len(seen["held"]) == 1, seen


def test_c3_staged_inode_is_still_pinned_at_the_reopen_and_at_the_replace(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    real_open, real_replace = os.open, os.replace
    held_at = {}

    def spying_open(path, flags, *a, **k):
        if str(path).endswith(".publish-tmp") and not flags & os.O_CREAT:
            held_at["reopen"] = len(_fds_holding(path))
        return real_open(path, flags, *a, **k)

    def spying_replace(src, dst):
        held_at["replace"] = len(_fds_holding(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "open", spying_open)
    monkeypatch.setattr(os, "replace", spying_replace)
    assert sp.publish(_cfg(d), _writer).ok
    # the pinned descriptor, plus the reopened one at the replace (closed just before it)
    assert held_at["reopen"] == 1 and held_at["replace"] == 1, held_at


def test_c3_substitute_made_while_the_inode_is_pinned_never_shares_its_number(
        tmp_path, monkeypatch):
    # The race cell above, with its premise checked: the substituted file gets a DIFFERENT
    # (dev, ino) than the pinned one, so the identity compare refuses it on every filesystem.
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)
    real_open = os.open
    seen = {}

    def swapping_open(path, flags, *a, **k):
        if str(path).endswith(".publish-tmp") and not flags & os.O_CREAT:
            pinned = os.fstat(_fds_holding(path)[0])
            os.unlink(path)
            with open(path, "wb") as f:
                f.write(b"someone else's file")
            new = os.lstat(path)
            seen["same"] = (new.st_dev, new.st_ino) == (pinned.st_dev, pinned.st_ino)
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", swapping_open)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "staged_replaced", d, dest, payload)
    assert seen["same"] is False


def _refusal_cases(tmp_path, monkeypatch):
    """(name, writer, patch) for every refusal path after staging, plus one success."""
    target = tmp_path / "leak-target"
    target.write_bytes(b"t")

    def unlink_and_fifo(path):
        os.unlink(path)
        os.mkfifo(path)

    def unlink_and_symlink(path):
        os.unlink(path)
        os.symlink(str(target), path)

    def hard_link(path):
        _writer(path)
        os.link(path, path + ".x")

    def wal(path):
        _writer(path)
        with open(path + "-wal", "wb") as f:
            f.write(b"x")

    def boom(path):
        raise RuntimeError("boom")

    def bad(*a, **k):
        raise OSError(5, "injected")

    cases = [
        ("success", _writer, None),
        ("writer_raises", boom, None),
        ("empty", lambda p: None, None),
        ("fifo", unlink_and_fifo, None),
        ("symlink", unlink_and_symlink, None),
        ("hard_link", hard_link, None),
        ("sidecar", wal, None),
        ("fsync", _writer, ("fsync", bad)),
        ("fchmod", _writer, ("fchmod", bad)),
        ("replace", _writer, ("replace", bad)),
    ]
    return cases


@pytest.mark.parametrize("name", ["success", "writer_raises", "empty", "fifo", "symlink",
                                  "hard_link", "sidecar", "fsync", "fchmod", "replace",
                                  "swap_race", "wrong_group"])
def test_c3_no_path_leaks_the_held_descriptor(tmp_path, monkeypatch, name):
    d = _mkdir(tmp_path)
    cases = {n: (w, p) for n, w, p in _refusal_cases(tmp_path, monkeypatch)}
    before = _open_fds()  # measured before any patch, so the listing helpers are unpatched
    real_open, real_fstat = os.open, os.fstat
    writer = _writer
    if name == "swap_race":
        def swapping_open(path, flags, *a, **k):
            if str(path).endswith(".publish-tmp") and not flags & os.O_CREAT:
                os.unlink(path)
                with open(path, "wb") as f:
                    f.write(b"x")
            return real_open(path, flags, *a, **k)

        monkeypatch.setattr(os, "open", swapping_open)
    elif name == "wrong_group":
        def other_group_fstat(fd):
            st = real_fstat(fd)
            if stat.S_ISREG(st.st_mode):
                lst = list(st)
                lst[5] = st.st_gid + 1
                return os.stat_result(lst)
            return st

        monkeypatch.setattr(os, "fstat", other_group_fstat)
    else:
        writer, patch = cases[name]
        if patch is not None:
            monkeypatch.setattr(os, patch[0], patch[1])
    res = sp.publish(_cfg(d), writer)
    monkeypatch.undo()
    after = _open_fds()
    for n in os.listdir(d):
        if n.endswith(".x"):
            os.unlink(os.path.join(d, n))
    assert res.reason in sp.REASONS
    assert (res.reason == "published") == (name == "success"), res
    assert after == before, (name, res, sorted(after - before))


# --- C3 the three previously uncovered behaviours -----------------------------------------


def test_c3_mkstemp_failure_is_stage_failed_and_writes_nothing(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    called = []

    def bad(*a, **k):
        raise OSError(28, "no space for staging")

    monkeypatch.setattr(sp.tempfile, "mkstemp", bad)
    res = sp.publish(_cfg(d), lambda p: called.append(p))
    assert res.ok is False and res.reason == "stage_failed"
    assert "stage_failed" in sp.REASONS
    assert d in res.detail and "no space for staging" in res.detail
    assert called == [] and os.listdir(d) == []


def test_c3_fstat_failure_right_after_mkstemp_is_stage_failed_and_cleans_up(
        tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    called = []
    before = _open_fds()

    def bad(fd):
        raise OSError(5, "fstat refused")

    monkeypatch.setattr(os, "fstat", bad)
    res = sp.publish(_cfg(d), lambda p: called.append(p))
    monkeypatch.undo()
    assert res.ok is False and res.reason == "stage_failed"
    assert d in res.detail and "fstat refused" in res.detail
    assert called == [] and os.listdir(d) == []
    assert _open_fds() == before


def test_c3_fchmod_raising_is_staged_wrong_mode(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def bad(fd, mode):
        raise OSError(1, "chmod refused")

    monkeypatch.setattr(os, "fchmod", bad)
    res = sp.publish(_cfg(d), _writer)
    _assert_refused_clean(res, "staged_wrong_mode", d, dest, payload)


def test_c3_writer_raising_after_wal_removes_the_sidecar_too(tmp_path):
    d = _mkdir(tmp_path)
    dest, payload = _seed_dest(d)

    def w(path):
        with open(path + "-wal", "wb") as f:
            f.write(b"x")
        raise RuntimeError("after the wal")

    res = sp.publish(_cfg(d), w)
    _assert_refused_clean(res, "writer_failed", d, dest, payload)


# --- C4 sweep -----------------------------------------------------------------------------


def _touch(d, name, age_s):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(b"x")
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_c4_removes_old_own_matching(tmp_path):
    d = _mkdir(tmp_path)
    p = _touch(d, ".latest.db.abc.publish-tmp", 7200)
    assert sp.sweep_stale_staged(d) == [".latest.db.abc.publish-tmp"]
    assert not os.path.exists(p)


def test_c4_keeps_recent(tmp_path):
    d = _mkdir(tmp_path)
    p = _touch(d, ".latest.db.abc.publish-tmp", 10)
    assert sp.sweep_stale_staged(d) == []
    assert os.path.exists(p)


def test_c4_older_than_parameter(tmp_path):
    d = _mkdir(tmp_path)
    p = _touch(d, ".latest.db.abc.publish-tmp", 100)
    assert sp.sweep_stale_staged(d, older_than_s=50) == [".latest.db.abc.publish-tmp"]
    assert not os.path.exists(p)


@pytest.mark.parametrize("name", [
    "latest.db", ".latest.db.publish-tmp", ".latest.db.abc.publish-tmp.bak",
    "x.latest.db.abc.publish-tmp", ".other.abc.publish-tmp", ".latest.db.abc.tmp",
])
def test_c4_keeps_non_matching_names(tmp_path, name):
    d = _mkdir(tmp_path)
    p = _touch(d, name, 7200)
    assert sp.sweep_stale_staged(d) == []
    assert os.path.exists(p)


def test_c4_does_not_follow_or_remove_matching_symlink(tmp_path):
    d = _mkdir(tmp_path)
    target = tmp_path / "victim"
    target.write_text("precious")
    old = time.time() - 7200
    os.utime(target, (old, old))
    link = os.path.join(d, ".latest.db.abc.publish-tmp")
    os.symlink(str(target), link)
    assert sp.sweep_stale_staged(d) == []
    assert os.path.islink(link)
    assert target.read_text() == "precious"


def test_c4_keeps_matching_directory(tmp_path):
    d = _mkdir(tmp_path)
    sub = os.path.join(d, ".latest.db.abc.publish-tmp")
    os.mkdir(sub)
    old = time.time() - 7200
    os.utime(sub, (old, old))
    assert sp.sweep_stale_staged(d) == []
    assert os.path.isdir(sub)


def test_c4_keeps_files_not_owned_by_euid(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    p = _touch(d, ".latest.db.abc.publish-tmp", 7200)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    assert sp.sweep_stale_staged(d) == []
    assert os.path.exists(p)


def test_c4_never_raises(tmp_path):
    assert sp.sweep_stale_staged(str(tmp_path / "absent")) == []
    f = tmp_path / "afile"
    f.write_text("x")
    assert sp.sweep_stale_staged(str(f)) == []


def test_c4_unlink_error_is_skipped(tmp_path, monkeypatch):
    d = _mkdir(tmp_path)
    _touch(d, ".latest.db.a.publish-tmp", 7200)

    def bad(p, *a, **k):
        raise OSError(1, "nope")

    monkeypatch.setattr(os, "unlink", bad)
    monkeypatch.setattr(os, "remove", bad)
    assert sp.sweep_stale_staged(d) == []


def test_c4_symlinked_directory_is_not_followed(tmp_path):
    real = _mkdir(tmp_path, "real")
    p = _touch(real, ".latest.db.abc.publish-tmp", 7200)
    link = str(tmp_path / "link")
    os.symlink(real, link)
    assert sp.sweep_stale_staged(link) == []
    assert os.path.exists(p)


# --- REASONS ------------------------------------------------------------------------------


def test_reasons_cover_every_literal_in_the_module():
    tree = ast.parse(MODULE_SRC.read_text())
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
        if name == "PublishResult" and len(node.args) >= 2:
            arg = node.args[1]
        elif name in ("_refuse", "_fail"):
            arg = node.args[0] if node.args else None
        elif name == "_fail_staged" and len(node.args) >= 2:
            arg = node.args[1]
        else:
            arg = None
        for kw in node.keywords:
            if kw.arg == "reason" and name in ("PublishResult", "_refuse", "_fail", "_fail_staged"):
                arg = kw.value
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.add(arg.value)
    assert found, "scan found no reason literals: the scan itself is broken"
    assert found <= sp.REASONS, found - sp.REASONS
    # non-vacuity: the module really does produce every documented reason, except the ones
    # a caller of publish() refuses with before it gets here (engram_snapshot_narrow's
    # `view_not_narrow`, whose own test file checks it is produced there)
    assert sp.REASONS - found <= CALLER_REASONS, sp.REASONS - found
