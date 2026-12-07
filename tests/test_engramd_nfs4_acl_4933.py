"""Contract cells for the NFSv4 ACL refusal in the run/ read-back (#4933, part of #2652).

Written before the implementation (contract-first). The text below was first written
for the three NFSv4 names; since v3 (the "v3" paragraph below), every rule it states
for "each NFSv4 name" holds for `system.cifs_acl` too, whose refusal says
"CIFS/SMB ACL" instead. The contract:

  `_read_acl_entries(fd, run_dir, notsup=...)` also reads `system.nfs4_acl`,
  `system.nfs4_dacl` and `system.nfs4_sacl` through `os.getxattr(fd, name)` -- the fd,
  never a path -- in that order, before the two POSIX names, whatever the POSIX names
  answer. For EACH NFSv4 name (the first refusal wins):

    any bytes, b"" included        -> OwnerAclNotStripped naming that attribute, the
                                      words "NFSv4 ACL", the run dir (`where`, as today)
                                      and the remedy "move ENGRAM_HOME to a local
                                      filesystem"
    ENODATA / ENOTSUP / EOPNOTSUPP -> absent; exactly today's behaviour
    any other OSError              -> OwnerAclNotStripped "could not be verified",
                                      naming the attribute and the errno name

  With all three absent, the result is today's entries list AND today's `notsup` list.

v3 (security read): `system.cifs_acl` is a fourth non-POSIX name under the same
table, read after the three NFSv4 names and before the POSIX names (six reads, each
once); its refusal says "CIFS/SMB ACL". No non-POSIX name ever enters `notsup`.

Cells (C6, the end-to-end start() drive, lives in tests/test_engramd_acl_readback_3698.py):
  C1   POSIX ENODATA + a blob on system.nfs4_acl -> refusal with every required part
  C1b  POSIX EOPNOTSUPP + the same blob -> refusal; `notsup` stays empty
  C1c  each NFSv4 name alone refuses, and the refusal names that name
  C2   NFSv4 ENODATA -> today's entries and notsup, over three POSIX shapes
  C2b  as C2 with NFSv4 ENOTSUP, and with EOPNOTSUPP
  C3   EACCES / EIO on system.nfs4_acl -> "could not be verified" refusal
  C4   every getxattr target is the fd int; the NFSv4 names are read, in order, before
       the POSIX names, even when the access ACL is present
  C5   b"" on system.nfs4_acl refuses as in C1 (never decoded, never absent)

The C2/C2b expectations are written out by hand from what the CURRENT (pre-#4933)
function returns for the same POSIX answers -- never computed by calling a saved copy.

Everything runs on stand-ins for `os.getxattr` (keyed by attribute name) and `os.fstat`
(the mode bits for the fake fd), so the cells run on any host.
"""

from __future__ import annotations

import errno
import os
import struct
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engramd_owner as eo  # noqa: E402

ACCESS = "system.posix_acl_access"
DEFAULT = "system.posix_acl_default"
NFS4_ACL = "system.nfs4_acl"
NFS4_DACL = "system.nfs4_dacl"
NFS4_SACL = "system.nfs4_sacl"
NFS4_NAMES = (NFS4_ACL, NFS4_DACL, NFS4_SACL)
CIFS_ACL = "system.cifs_acl"
# v3 (security read): the four non-POSIX ACL names, in the contract's read order.
NON_POSIX_NAMES = NFS4_NAMES + (CIFS_ACL,)
# The exact read list (C4): each name once, the non-POSIX names before the POSIX ones.
READ_ORDER = NON_POSIX_NAMES + (ACCESS, DEFAULT)

FAKE_FD = 97531  # never a real fd: os.fstat is stood in for it
RUN_DIR = "/srv/nfs-home/engram/run"
REMEDY = "move ENGRAM_HOME to a local filesystem"
_UNDEF = 0xFFFFFFFF

# An NFSv4 ACL blob (opaque to the owner; any bytes count).
_NFS4_BLOB = b"\x00\x00\x00\x03" + b"\x00" * 60


def _posix_blob(entries) -> bytes:
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", t, p, i) for t, p, i in entries)


# An access ACL carrying a named user and a mask: decoded by today's function to
# ["user::rwx", "user:65534:rwx", "group::r-x", "mask::rwx", "other::r-x"].
_ACCESS_BLOB = _posix_blob([(1, 7, _UNDEF), (2, 7, 65534), (4, 5, _UNDEF), (16, 7, _UNDEF), (32, 5, _UNDEF)])
_ACCESS_DECODED = ["user::rwx", "user:65534:rwx", "group::r-x", "mask::rwx", "other::r-x"]

# Mode 0700 on the fake fd; today's function synthesises this triple when the access ACL is absent.
_MODE = 0o040700
_MODE_TRIPLE = ["user::rwx", "group::---", "other::---"]


def _err(code: int) -> OSError:
    return OSError(code, os.strerror(code))


class GetxattrByName:
    """os.getxattr / os.fstat stand-in. `answers`: name -> bytes (returned) or OSError
    (raised). A name with no answer raises ENODATA. Every call's (target, name) is
    recorded in `calls`."""

    def __init__(self):
        self.answers: dict[str, object] = {}
        self.calls: list[tuple[object, str]] = []

    def getxattr(self, target, name, *a, **k):
        self.calls.append((target, name))
        ans = self.answers.get(name, _err(errno.ENODATA))
        if isinstance(ans, BaseException):
            raise ans
        return ans


@pytest.fixture
def xattrs(monkeypatch):
    s = GetxattrByName()
    real_fstat = os.fstat

    def fstat(fd, *a, **k):
        if fd == FAKE_FD:
            return types.SimpleNamespace(st_mode=_MODE, st_uid=os.getuid() if hasattr(os, "getuid") else 0)
        return real_fstat(fd, *a, **k)

    monkeypatch.setattr(eo.os, "getxattr", s.getxattr, raising=False)
    monkeypatch.setattr(eo.os, "fstat", fstat)
    return s


def _read(notsup=None):
    return eo._read_acl_entries(FAKE_FD, RUN_DIR, notsup=notsup)


def _kind(name: str) -> str:
    return "CIFS/SMB ACL" if name == CIFS_ACL else "NFSv4 ACL"


def _assert_nfs4_refusal(msg: str, name: str) -> None:
    assert name in msg, f"refusal does not name {name}: {msg!r}"
    assert _kind(name) in msg, f"refusal does not say {_kind(name)!r}: {msg!r}"
    assert RUN_DIR in msg, f"refusal does not name the run dir: {msg!r}"
    assert REMEDY in msg, f"refusal does not carry the remedy: {msg!r}"
    # The reason sentence (#4933 fold): the owner "cannot judge" the ACL, so it
    # cannot verify the socket's access -- never "insecure". The source names the
    # kind with its article ("an NFSv4 ACL" / "a CIFS/SMB ACL").
    article = "a" if name == CIFS_ACL else "an"
    assert f"cannot judge {article} {_kind(name)}" in msg, f"refusal does not say it cannot judge the ACL: {msg!r}"
    assert "cannot verify that no ACL entry widens access to its socket" in msg, (
        f"refusal does not say what it cannot verify: {msg!r}"
    )
    assert "insecure" not in msg.lower(), f"refusal calls the ACL insecure: {msg!r}"
    assert msg.startswith("refusing to start:"), f"refusal does not lead with 'refusing to start:': {msg!r}"
    assert "(POSIX ACLs or none)" in msg, f"refusal remedy drops '(POSIX ACLs or none)': {msg!r}"


# -- C1: refusal, newer-kernel shape (POSIX names ENODATA) ---------------------


def test_c1_nfs4_blob_refuses_with_every_required_part(xattrs):
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    xattrs.answers[NFS4_ACL] = _NFS4_BLOB
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    assert isinstance(ei.value, RuntimeError)
    _assert_nfs4_refusal(str(ei.value), NFS4_ACL)


# -- C1b: refusal, older-kernel shape (POSIX names EOPNOTSUPP) -----------------


def test_c1b_nfs4_blob_refuses_when_posix_names_answer_eopnotsupp(xattrs):
    xattrs.answers[ACCESS] = _err(errno.EOPNOTSUPP)
    xattrs.answers[DEFAULT] = _err(errno.EOPNOTSUPP)
    xattrs.answers[NFS4_ACL] = _NFS4_BLOB
    notsup: list[str] = []
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read(notsup=notsup)
    _assert_nfs4_refusal(str(ei.value), NFS4_ACL)
    assert notsup == [], f"the refusal must win: notsup got the no-ACL entries {notsup!r}"


# -- C1c: each non-POSIX name refuses alone (v3: system.cifs_acl too) ----------


@pytest.mark.parametrize("name", NON_POSIX_NAMES)
def test_c1c_each_nfs4_name_alone_refuses_and_is_named(xattrs, name):
    for other in NON_POSIX_NAMES:
        xattrs.answers[other] = _err(errno.ENODATA)
    xattrs.answers[name] = _NFS4_BLOB
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    msg = str(ei.value)
    _assert_nfs4_refusal(msg, name)
    if name == CIFS_ACL:
        assert "a CIFS/SMB ACL" in msg and "an CIFS" not in msg, f"wrong article: {msg!r}"
    for other in NON_POSIX_NAMES:
        if other != name:
            assert other not in msg, f"refusal names {other}, which answered ENODATA: {msg!r}"


# -- C2 / C2b: all three NFSv4 names absent -> today's result exactly ----------

# (POSIX access answer, POSIX default answer, today's entries, today's notsup)
_POSIX_SHAPES = [
    pytest.param(
        _err(errno.ENOTSUP), _err(errno.ENOTSUP), _MODE_TRIPLE, [ACCESS, DEFAULT], id="both-enotsup"
    ),
    pytest.param(_err(errno.ENODATA), _err(errno.ENODATA), _MODE_TRIPLE, [], id="both-enodata"),
    pytest.param(_ACCESS_BLOB, _err(errno.ENODATA), _ACCESS_DECODED, [], id="access-blob-present"),
]


@pytest.mark.parametrize("access,default,want_entries,want_notsup", _POSIX_SHAPES)
def test_c2_nfs4_enodata_leaves_todays_result_unchanged(xattrs, access, default, want_entries, want_notsup):
    for n in NON_POSIX_NAMES:
        xattrs.answers[n] = _err(errno.ENODATA)
    xattrs.answers[ACCESS] = access
    xattrs.answers[DEFAULT] = default
    notsup: list[str] = []
    assert _read(notsup=notsup) == want_entries
    assert not set(notsup) & set(NON_POSIX_NAMES), f"a non-POSIX name entered notsup: {notsup!r}"
    assert notsup == want_notsup


@pytest.mark.parametrize(
    "nfs4_errno", [pytest.param(errno.ENOTSUP, id="enotsup"), pytest.param(errno.EOPNOTSUPP, id="eopnotsupp")]
)
@pytest.mark.parametrize("access,default,want_entries,want_notsup", _POSIX_SHAPES)
def test_c2b_nfs4_notsup_leaves_todays_result_unchanged(
    xattrs, nfs4_errno, access, default, want_entries, want_notsup
):
    """The NFSv4 names answering ENOTSUP/EOPNOTSUPP must not add themselves to `notsup`:
    the caller's no-ACL log line counts exactly the two POSIX names."""
    for n in NON_POSIX_NAMES:
        xattrs.answers[n] = _err(nfs4_errno)
    xattrs.answers[ACCESS] = access
    xattrs.answers[DEFAULT] = default
    notsup: list[str] = []
    assert _read(notsup=notsup) == want_entries
    assert not set(notsup) & set(NON_POSIX_NAMES), f"a non-POSIX name entered notsup: {notsup!r}"
    assert notsup == want_notsup


# -- C3: any other error on the NFSv4 read refuses -----------------------------


@pytest.mark.parametrize("code", [pytest.param(errno.EACCES, id="eacces"), pytest.param(errno.EIO, id="eio")])
def test_c3_other_nfs4_errors_refuse_as_unverified(xattrs, code):
    xattrs.answers[NFS4_ACL] = _err(code)
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    msg = str(ei.value)
    assert "could not be verified" in msg
    assert NFS4_ACL in msg
    assert errno.errorcode[code] in msg
    assert RUN_DIR in msg


# -- C4: read by fd, always; NFSv4 first, even when the access ACL is present --


@pytest.mark.parametrize(
    "access",
    [pytest.param(_err(errno.ENODATA), id="access-absent"), pytest.param(_ACCESS_BLOB, id="access-present")],
)
def test_c4_every_read_is_by_fd_and_nfs4_names_come_first(xattrs, access):
    for n in NON_POSIX_NAMES:
        xattrs.answers[n] = _err(errno.ENODATA)
    xattrs.answers[ACCESS] = access
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    _read()
    names = [n for _t, n in xattrs.calls]
    assert NFS4_ACL in names, f"the NFSv4 read did not happen: {names!r}"
    posix_at = [i for i, n in enumerate(names) if n in (ACCESS, DEFAULT)]
    nfs4_at = [i for i, n in enumerate(names) if n in NFS4_NAMES]
    assert posix_at and max(nfs4_at) < min(posix_at), f"NFSv4 names must be read before the POSIX names: {names!r}"
    # v3: the exact read list -- six reads, each name once, in the contract's order.
    assert names == list(READ_ORDER), f"read list is not exactly {list(READ_ORDER)!r}: {names!r}"
    for target, name in xattrs.calls:
        assert isinstance(target, int) and target == FAKE_FD, f"{name} read through {target!r}, not the fd"


# -- C5: an empty blob refuses -------------------------------------------------


def test_c5_empty_nfs4_blob_refuses_as_c1(xattrs):
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    xattrs.answers[NFS4_ACL] = b""
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    _assert_nfs4_refusal(str(ei.value), NFS4_ACL)


# -- Every refusal cell over every non-POSIX name (#4933 fold, review r1) -------
# C3 and C5 above exercise system.nfs4_acl only; an implementation that swallowed
# errors on nfs4_dacl / nfs4_sacl / cifs_acl, or counted b"" as absent on them,
# passed every cell. These run the same refusals on each of the four names.


@pytest.mark.parametrize("code", [pytest.param(errno.EACCES, id="eacces"), pytest.param(errno.EIO, id="eio")])
@pytest.mark.parametrize("name", NON_POSIX_NAMES)
def test_c3b_other_errors_on_each_non_posix_name_refuse_as_unverified(xattrs, name, code):
    for other in NON_POSIX_NAMES:
        xattrs.answers[other] = _err(errno.ENODATA)
    xattrs.answers[name] = _err(code)
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    msg = str(ei.value)
    assert "could not be verified" in msg, f"not refused as unverified: {msg!r}"
    assert name in msg, f"refusal does not name {name}: {msg!r}"
    assert errno.errorcode[code] in msg, f"refusal does not name {errno.errorcode[code]}: {msg!r}"
    assert RUN_DIR in msg, f"refusal does not name the run dir: {msg!r}"


@pytest.mark.parametrize("name", NON_POSIX_NAMES)
def test_c5b_empty_blob_on_each_non_posix_name_refuses_as_c1(xattrs, name):
    for other in NON_POSIX_NAMES:
        xattrs.answers[other] = _err(errno.ENODATA)
    xattrs.answers[name] = b""
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    _assert_nfs4_refusal(str(ei.value), name)


# -- C7: ERANGE on any non-POSIX name refuses (never absent) -------------------


@pytest.mark.parametrize("name", NON_POSIX_NAMES)
def test_c7_erange_on_each_non_posix_name_refuses_as_unverified(xattrs, name):
    for other in NON_POSIX_NAMES:
        xattrs.answers[other] = _err(errno.ENODATA)
    xattrs.answers[name] = _err(errno.ERANGE)
    xattrs.answers[ACCESS] = _err(errno.ENODATA)
    xattrs.answers[DEFAULT] = _err(errno.ENODATA)
    with pytest.raises(eo.OwnerAclNotStripped) as ei:
        _read()
    msg = str(ei.value)
    assert "could not be verified" in msg, f"ERANGE not refused as unverified: {msg!r}"
    assert name in msg, f"refusal does not name {name}: {msg!r}"
    assert "ERANGE" in msg, f"refusal does not name ERANGE: {msg!r}"
