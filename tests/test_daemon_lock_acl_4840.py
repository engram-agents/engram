"""Contract cells (written before the implementation) for engram-alpha #4840:
the surface daemon's lock-directory guard must judge EFFECTIVE access from the
access ACL, not the raw mode bits.

On Linux the ACL mask is what ``st_mode`` reports in the group-class bits, so a
lock directory whose mask is non-zero while every non-owner entry is
zero-effective reads e.g. ``0o740`` and was falsely refused. A directory whose
ACL grants a REAL effective permission to another principal (the reported shape:
``user:<other>:r--`` under ``mask::r--``) must stay refused, now naming the
grantor and the ``chmod 700 <lock path>`` remedy. With no access ACL, the mode
fallback admits setgid/sticky bits when the owner has rwx and no group/other
bits.

Cells:
  D1a  mask::r--, no named entry (mode reads 0o740) -> acquires, mode 0o700,
       access-ACL mask perm 0 afterwards.
  D1b  named group zero-effective under mask::--- -> acquires, mode 0o700.
  D1c  a D1 shape held by this process -> second acquire in another process
       raises DaemonLockHeld, not DaemonLockUnusable.
  D1d  a fresh lock directory created under an owner-masking umask (0o277 /
       0o177) is normalised to 0o700 before the ACL check -> acquires, mode
       0o700, and a second acquire succeeds; a pre-existing 0o500 directory
       is still refused "has mode 0o500, not 0o700".
  D2a  the reported shape (named user effective r-- under mask::r--) -> refused;
       message names user:<uid>:r--, mask::r--, chmod 700 <lock path> and the
       lock path, and carries no delete/remove remedy word.
  D2b  plain 0o755, no ACL -> refused, "has mode 0o755, not 0o700".
  D2c  owning group::r-- under mask::r-- -> refused naming group::r--
       (effective r--); the mask is never applied to user:: or other:: in
       the printed effective permission.
  D2d  the printed ``chmod 700 <lock path>`` remedy leads to an acquire for
       four refusal shapes: named user under mask::r-- (the reported shape),
       group::r-- under mask::r--, user::r-x under mask::---, other::r--
       under mask::---.
  D3a  plain 0o700 -> acquires.
  D3b  symlink at the lock path -> refused.
  D3c  foreign-owned directory -> refused.
  D3d  malformed access ACLs refuse naming "unparsable"; an owner entry without
       rwx refuses naming user::; other::r-- refuses naming other::.
  D3e  ENODATA / EOPNOTSUPP / ENOTSUP fall back to the mode rule; EIO and EACCES
       refuse, naming the ACL read failure.
  D4a  a held lock raises DaemonLockHeld.
  D4b  mkdir(0o700) under a default named-user ACL (mask::---) acquires, 0o700.
  D4c  no-ACL dir with setgid / sticky bits is accepted and normalized to 0o700
       (the stated change vs the old exact mode == 0o700 rule).
  D4d  named user zero-effective under mask::--- -> acquires.
"""

import errno
import os
import re
import stat
import struct
import subprocess
import sys
from pathlib import Path

import pytest

import engram_core as ec

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"
ACL = "system.posix_acl_access"
DEFAULT_ACL = "system.posix_acl_default"
_NONE = 0xFFFFFFFF

USER_OBJ = 0x01
USER = 0x02
GROUP_OBJ = 0x04
GROUP = 0x08
MASK = 0x10
OTHER = 0x20

_REMEDY_RE = re.compile(r"delet|remov|\brm\b", re.IGNORECASE)


def _blob(entries):
    """Linux POSIX ACL xattr blob: little-endian u32 version 2, then 8-byte
    entries (u16 tag, u16 perm, u32 id)."""
    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perm, ident) for tag, perm, ident in entries
    )


def _set_acl(path, entries):
    blob = _blob(entries)
    os.setxattr(path, ACL, blob, follow_symlinks=False)
    return blob


def _set_default_acl(path, entries):
    blob = _blob(entries)
    os.setxattr(path, DEFAULT_ACL, blob, follow_symlinks=False)
    return blob


def _acl_entries(path):
    blob = os.getxattr(path, ACL, follow_symlinks=False)
    assert struct.unpack_from("<I", blob, 0)[0] == 2, blob.hex()
    return [
        struct.unpack_from("<HHI", blob, off) for off in range(4, len(blob), 8)
    ]


def _other_uid():
    uid = os.getuid()
    return 65534 if uid != 65534 else 65533


def _other_gid():
    gid = os.getgid()
    return 65534 if gid != 65534 else 65533


@pytest.fixture(scope="module", autouse=True)
def _posix_acl_filesystem(tmp_path_factory):
    """Skip the whole module where a real set/get round trip of
    ``system.posix_acl_access`` cannot happen unprivileged. Only the
    cannot-carry errnos skip; any other OSError is raised so the cells can
    never pass vacuously."""
    if not (hasattr(os, "setxattr") and hasattr(os, "getxattr")):
        pytest.skip(
            "platform does not expose os.setxattr/os.getxattr (macOS/Windows): "
            "POSIX ACLs are not readable through the xattr API here"
        )
    probe = tmp_path_factory.mktemp("acl-probe") / "probe"
    probe.write_text("x")
    cannot_carry = {
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.ENOSYS,
        errno.EPERM,
    }
    try:
        blob = _set_acl(
            probe,
            [
                (USER_OBJ, 0o6, _NONE),
                (USER, 0o4, os.getuid()),
                (GROUP_OBJ, 0o4, _NONE),
                (MASK, 0o4, _NONE),
                (OTHER, 0o4, _NONE),
            ],
        )
        got = os.getxattr(probe, ACL, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in cannot_carry:
            name = errno.errorcode.get(exc.errno, str(exc.errno))
            pytest.skip(
                f"filesystem cannot carry {ACL} unprivileged ({name}: {exc})"
            )
        raise
    if got != blob:
        pytest.skip(
            "filesystem accepted the ACL blob but did not return it verbatim; "
            f"ACL checks are not observable here (got {got.hex()})"
        )


_CHILD_ACQUIRE = (
    "import os, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import engram_core\n"
    "try:\n"
    "    fd = engram_core.acquire_daemon_lock(sys.argv[2])\n"
    "except Exception as exc:\n"
    "    print(type(exc).__name__)\n"
    "    sys.exit(0)\n"
    "print('ACQUIRED')\n"
    "os.close(fd)\n"
)


def _acquire_in_child(path):
    """Run acquire_daemon_lock in a separate process and return the result
    label: the exception class name, or ACQUIRED."""
    r = subprocess.run(
        [sys.executable, "-c", _CHILD_ACQUIRE, str(SRC), str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, (r.returncode, r.stderr[-800:])
    lines = r.stdout.strip().splitlines()
    assert lines, (r.stdout, r.stderr[-800:])
    return lines[-1]


# ---------------------------------------------------------------------------
# D1: zero-effective masks and named entries are accepted
# ---------------------------------------------------------------------------
def test_d1a_nonzero_mask_with_no_named_entry_acquires(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o740

    fd = ec.acquire_daemon_lock(str(d))
    try:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, oct(
            stat.S_IMODE(d.stat().st_mode)
        )
        mask_perms = [perm for tag, perm, _ in _acl_entries(d) if tag == MASK]
        assert mask_perms == [0], _acl_entries(d)
    finally:
        os.close(fd)


def test_d1b_named_group_zero_effective_under_mask_acquires(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o7, _NONE),
            (GROUP, 0o5, _other_gid()),
            (MASK, 0o0, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o700

    fd = ec.acquire_daemon_lock(str(d))
    try:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    finally:
        os.close(fd)


def test_d1c_second_acquire_in_another_process_raises_held(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    fd = ec.acquire_daemon_lock(str(d))
    try:
        assert _acquire_in_child(d) == "DaemonLockHeld"
    finally:
        os.close(fd)


@pytest.mark.parametrize("umask", [0o277, 0o177], ids=["0277", "0177"])
def test_d1d_fresh_lockdir_under_owner_masking_umask_acquires(tmp_path, umask):
    d = tmp_path / "lockdir"
    old_umask = os.umask(umask)
    try:
        fd = ec.acquire_daemon_lock(str(d))
        try:
            assert stat.S_IMODE(d.stat().st_mode) == 0o700, oct(
                stat.S_IMODE(d.stat().st_mode)
            )
        finally:
            os.close(fd)
        fd = ec.acquire_daemon_lock(str(d))
        os.close(fd)
    finally:
        os.umask(old_umask)


def test_d1d_existing_mode_0500_directory_is_refused(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o500)

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    assert "has mode 0o500, not 0o700" in str(excinfo.value)


# ---------------------------------------------------------------------------
# D2: real grants stay refused, with the grantor and the remedy
# ---------------------------------------------------------------------------
def test_d2a_effective_named_user_read_is_refused_with_grantor_and_remedy(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    uid = _other_uid()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (USER, 0o4, uid),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o740

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    assert f"user:{uid}" in msg, msg
    assert "r--" in msg, msg
    assert "(effective r--)" in msg, msg
    assert "mask::r--" in msg, msg
    assert f"chmod 700 {d}" in msg, msg
    assert str(d) in msg, msg
    assert not _REMEDY_RE.search(msg), msg


def test_d2b_plain_0755_directory_is_refused_with_plain_mode_message(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o755)

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    assert "has mode 0o755, not 0o700" in str(excinfo.value)


def test_d2c_effective_owning_group_read_is_refused_with_grantor_and_remedy(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o4, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o740

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    assert "group::r-- (effective r--)" in msg, msg
    assert "mask::r--" in msg, msg
    assert f"chmod 700 {d}" in msg, msg
    assert str(d) in msg, msg
    assert not _REMEDY_RE.search(msg), msg


_D2D_SHAPES = [
    (
        "named-user-under-mask",
        lambda: [
            (USER_OBJ, 0o7, _NONE),
            (USER, 0o4, _other_uid()),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    ),
    (
        "owning-group-under-mask",
        lambda: [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o4, _NONE),
            (MASK, 0o4, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    ),
    (
        "owner-without-rwx",
        lambda: [
            (USER_OBJ, 0o5, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    ),
    (
        "other-read",
        lambda: [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o4, _NONE),
        ],
    ),
]


@pytest.mark.parametrize("shape,entries", _D2D_SHAPES, ids=[n for n, _ in _D2D_SHAPES])
def test_d2d_printed_chmod_700_remedy_leads_to_acquire(tmp_path, shape, entries):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(d, entries())

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    cmd = f"chmod 700 {d}"
    assert cmd in msg, msg

    subprocess.run(["chmod", "700", str(d)], check=True)
    fd = ec.acquire_daemon_lock(str(d))
    os.close(fd)


# ---------------------------------------------------------------------------
# D3: pinned existing refusals and the fail-closed ACL paths
# ---------------------------------------------------------------------------
def test_d3a_plain_0700_directory_acquires(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o700)

    fd = ec.acquire_daemon_lock(str(d))
    os.close(fd)


def test_d3b_symlink_at_lock_path_is_refused(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    os.chmod(target, 0o700)
    link = tmp_path / "lockdir"
    link.symlink_to(target)

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(link))
    assert "symbolic link" in str(excinfo.value)


def test_d3c_foreign_owned_directory_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o700)
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    assert "owned by uid" in str(excinfo.value)


_MALFORMED_BLOBS = [
    (
        "truncated",
        _blob(
            [(USER_OBJ, 0o7, _NONE), (GROUP_OBJ, 0o0, _NONE), (OTHER, 0o0, _NONE)]
        )[:10],
    ),
    (
        "version3",
        struct.pack("<I", 3)
        + _blob(
            [(USER_OBJ, 0o7, _NONE), (GROUP_OBJ, 0o0, _NONE), (OTHER, 0o0, _NONE)]
        )[4:],
    ),
    (
        "unknown_tag",
        _blob(
            [
                (USER_OBJ, 0o7, _NONE),
                (0x40, 0o0, _NONE),
                (GROUP_OBJ, 0o0, _NONE),
                (OTHER, 0o0, _NONE),
            ]
        ),
    ),
    (
        "missing_other",
        _blob([(USER_OBJ, 0o7, _NONE), (GROUP_OBJ, 0o0, _NONE)]),
    ),
    (
        "duplicate_user_obj",
        _blob(
            [
                (USER_OBJ, 0o7, _NONE),
                (USER_OBJ, 0o7, _NONE),
                (GROUP_OBJ, 0o0, _NONE),
                (OTHER, 0o0, _NONE),
            ]
        ),
    ),
    (
        "perm_bits_outside_0o7",
        _blob(
            [
                (USER_OBJ, 0o7, _NONE),
                (GROUP_OBJ, 0o10, _NONE),
                (MASK, 0o0, _NONE),
                (OTHER, 0o0, _NONE),
            ]
        ),
    ),
    (
        "missing_user_obj",
        _blob([(GROUP_OBJ, 0o0, _NONE), (OTHER, 0o0, _NONE)]),
    ),
    (
        "missing_group_obj",
        _blob([(USER_OBJ, 0o7, _NONE), (OTHER, 0o0, _NONE)]),
    ),
]


@pytest.mark.parametrize("name,blob", _MALFORMED_BLOBS, ids=[n for n, _ in _MALFORMED_BLOBS])
def test_d3d_malformed_access_acl_is_refused_as_unparsable(tmp_path, monkeypatch, name, blob):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o700)

    def fake_getxattr(path, attribute, **kwargs):
        assert isinstance(path, int), f"expected the fd form, got {path!r}"
        assert attribute == ACL, attribute
        return blob

    monkeypatch.setattr(os, "getxattr", fake_getxattr)
    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    assert "unparsable" in str(excinfo.value)


def test_d3d_owner_entry_without_rwx_is_refused_naming_user(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    # A mask entry keeps the ACL as an xattr; the kernel folds a bare 3-entry
    # ACL into the mode bits and stores no xattr at all.
    _set_acl(
        d,
        [
            (USER_OBJ, 0o5, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o500

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    assert "user::r-x" in msg, msg
    assert "(effective r-x)" in msg, msg
    assert "(effective ---)" not in msg, msg
    assert f"chmod 700 {d}" in msg, msg


def test_d3d_other_read_is_refused_naming_other(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o4, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o704

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    assert "other::r--" in msg, msg
    assert "(effective r--)" in msg, msg
    assert "(effective ---)" not in msg, msg
    assert f"chmod 700 {d}" in msg, msg


def _raise_getxattr(code):
    def raiser(path, attribute, **kwargs):
        raise OSError(code, os.strerror(code))

    return raiser


@pytest.mark.parametrize("code_name", ["ENODATA", "EOPNOTSUPP", "ENOTSUP"])
def test_d3e_absent_or_unsupported_acl_falls_back_to_mode(
    tmp_path, monkeypatch, code_name
):
    code = getattr(errno, code_name, errno.EOPNOTSUPP)
    monkeypatch.setattr(os, "getxattr", _raise_getxattr(code))

    good = tmp_path / "good"
    good.mkdir()
    os.chmod(good, 0o700)
    fd = ec.acquire_daemon_lock(str(good))
    os.close(fd)

    bad = tmp_path / "bad"
    bad.mkdir()
    os.chmod(bad, 0o755)
    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(bad))
    assert "has mode 0o755, not 0o700" in str(excinfo.value)


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_d3e_other_getxattr_errors_refuse_and_name_the_read_failure(
    tmp_path, monkeypatch, code
):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o700)
    monkeypatch.setattr(os, "getxattr", _raise_getxattr(code))

    with pytest.raises(ec.DaemonLockUnusable) as excinfo:
        ec.acquire_daemon_lock(str(d))
    msg = str(excinfo.value)
    assert "access ACL" in msg, msg
    assert errno.errorcode.get(code, str(code)) in msg, msg


# ---------------------------------------------------------------------------
# D4: pinned holder, default-ACL creation, setgid/sticky, zero-effective named
# ---------------------------------------------------------------------------
def test_d4a_held_lock_raises_daemon_lock_held_not_unusable(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    os.chmod(d, 0o700)

    fd = ec.acquire_daemon_lock(str(d))
    try:
        with pytest.raises(ec.DaemonLockHeld):
            ec.acquire_daemon_lock(str(d))
    finally:
        os.close(fd)


def test_d4b_lockdir_created_under_default_named_user_acl_acquires(tmp_path):
    uid = _other_uid()
    _set_default_acl(
        tmp_path,
        [
            (USER_OBJ, 0o7, _NONE),
            (USER, 0o5, uid),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    d = tmp_path / "lockdir"

    fd = ec.acquire_daemon_lock(str(d))
    try:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, oct(
            stat.S_IMODE(d.stat().st_mode)
        )
    finally:
        os.close(fd)


@pytest.mark.parametrize("mode", [0o2700, 0o1700])
def test_d4c_setgid_or_sticky_no_acl_directory_is_accepted_and_normalized(tmp_path, mode):
    d = tmp_path / "lockdir"
    d.mkdir()
    with pytest.raises(OSError) as excinfo:
        os.getxattr(d, ACL, follow_symlinks=False)
    assert excinfo.value.errno == errno.ENODATA
    os.chmod(d, mode)
    assert stat.S_IMODE(d.stat().st_mode) == mode

    fd = ec.acquire_daemon_lock(str(d))
    try:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, oct(
            stat.S_IMODE(d.stat().st_mode)
        )
    finally:
        os.close(fd)


def test_d4d_named_user_zero_effective_under_mask_is_accepted(tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    _set_acl(
        d,
        [
            (USER_OBJ, 0o7, _NONE),
            (USER, 0o5, _other_uid()),
            (GROUP_OBJ, 0o0, _NONE),
            (MASK, 0o0, _NONE),
            (OTHER, 0o0, _NONE),
        ],
    )
    assert stat.S_IMODE(d.stat().st_mode) == 0o700

    fd = ec.acquire_daemon_lock(str(d))
    os.close(fd)
