"""Contract tests for engram-agents/engram#5025 -- agent-added baton repo rows
(storage option b: append-only per-agent files beside the admin map).

Written BEFORE the implementation (contract-first). Rule under test: an agent
row may DEFINE a prefix, never REDEFINE one; logins stay admin-locked.

Cells (C-numbers are the spec's):
  C1  admin keys `allowed_orgs` / `row_writers`: optional; malformed = LoginMapError
  C2  rows dir is DERIVED (`baton-repos.d/` beside the admin map)
  C3  per-file trust on one fd (nofollow, regular, not g/o-writable, append flag,
      uid -> agent -> file name, 64 KiB cap incl. growth during read)
  C4  row validation (line size, UTF-8, exact keys, shared prefix normalizer, repo
      slug, allowed_orgs, admin-prefix refusal, first-row-wins, cross-file conflict)
  C5  LoginMap.repos / .repos_admin / .row_report
  C6  bound_repo and advance_gate (OFF branch here) read the merged table
  C7  writer `baton repo-add`
  C9  admin file bytes unchanged by load and by repo-add
Added later: admin-wins at the consumers, and the `baton repo-list` contract.
(C0, the one-fixture cell across the server consumers, is in
src/forum/tests/test_baton_gate_repo_rows_5025.py.)

The tests cannot chattr or chown to root, so the append-flag read, the fstat and
the growth-during-read point are injected through the loader's `_row_flags`,
`_row_fstat` and `_row_after_stat` seams (the same family as `trust_anchor` and
`_before_leaf_open`). Identities and repos are SYNTHETIC.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = _ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.append(_TOOLS_DIR.as_posix())

import baton_gate  # noqa: E402

# Measured on the real host: FS_IOC_GETFLAGS on the open fd.
FLAGS_APPEND = 0x80020   # append bit set
FLAGS_PLAIN = 0x80000    # append bit clear
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
ME = os.getuid()
UID_A = 40001
UID_B = 40002
REPO = "example-org/example-repo"
AGENT_REPO = "example-org/agent-repo"
OTHER_REPO = "example-org/other-repo"

# The admin prefixes documented in docs/baton-protocol.md (the live table has more).
DOC_ADMIN_PREFIXES = ["PR", "UMWELT-PR", "PAPER-PR", "WEBSITE-PR", "LAB-PR", "GPUB-PR", "STUDIO-PR"]


def admin_map(**extra) -> dict:
    data = {
        "version": 1,
        "map": {"example-agent-a": ["example-gh-a"], "example-agent-b": ["example-gh-b"]},
        "repos": {"PR": REPO, "UMWELT-PR": "example-org/umwelt-repo"},
        "allowed_orgs": ["example-org"],
        "row_writers": {"agent-a": UID_A, "agent-b": UID_B},
    }
    for k, v in extra.items():
        if v is _DROP:
            data.pop(k, None)
        else:
            data[k] = v
    return data


_DROP = object()


def row(prefix, repo, added_at="2026-12-01T00:00:00Z") -> str:
    return json.dumps({"prefix": prefix, "repo": repo, "added_at": added_at})


class Fx:
    """A scratch cfg dir: cfg/baton-login-map.json + cfg/baton-repos.d/<agent>.jsonl."""

    def __init__(self, tmp_path: Path, data=None):
        self.tmp = tmp_path
        self.cfg = tmp_path / "cfg"
        self.cfg.mkdir()
        os.chmod(self.cfg, 0o755)
        self.map_path = self.cfg / "baton-login-map.json"
        self.rows_dir = self.cfg / "baton-repos.d"
        self.set_map(admin_map() if data is None else data)
        self.uid_of_ino: dict = {}
        self.flags_of_ino: dict = {}
        self.after_stat = None

    def set_map(self, data):
        self.map_path.write_text(data if isinstance(data, str) else json.dumps(data))
        os.chmod(self.map_path, 0o644)

    def mkdir(self, mode=0o755):
        self.rows_dir.mkdir(exist_ok=True)
        os.chmod(self.rows_dir, mode)

    def put(self, name, lines, *, uid=UID_A, flags=FLAGS_APPEND, mode=0o644, raw=None):
        self.mkdir() if not self.rows_dir.exists() else None
        p = self.rows_dir / name
        if raw is not None:
            p.write_bytes(raw)
        else:
            p.write_text("".join(ln + "\n" for ln in lines))
        os.chmod(p, mode)
        ino = os.stat(p).st_ino
        self.uid_of_ino[ino] = uid
        self.flags_of_ino[ino] = flags
        return p

    # seams ---------------------------------------------------------------
    def _fstat(self, fd):
        st = os.fstat(fd)
        uid = self.uid_of_ino.get(st.st_ino, st.st_uid)
        return types.SimpleNamespace(st_mode=st.st_mode, st_uid=uid, st_size=st.st_size,
                                     st_ino=st.st_ino)

    def _flags(self, fd):
        return self.flags_of_ino.get(os.fstat(fd).st_ino, FLAGS_PLAIN)

    def load(self, **kw):
        kw.setdefault("_row_fstat", self._fstat)
        kw.setdefault("_row_flags", self._flags)
        if self.after_stat is not None:
            kw.setdefault("_row_after_stat", self.after_stat)
        return baton_gate._load_login_map(
            str(self.map_path), extra_trusted_uids=(ME,), trust_anchor=str(self.tmp), **kw)


@pytest.fixture
def fx(tmp_path):
    return Fx(tmp_path)


@contextlib.contextmanager
def deadline(seconds=5):
    """Fail (never hang) when the body blocks, e.g. an open() on a FIFO."""
    def boom(*_a):
        raise TimeoutError(f"blocked for more than {seconds}s")
    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def reasons(m) -> str:
    return " | ".join(f"{r.file}:{r.line}:{r.reason}" for r in m.row_report)


# ---------------------------------------------------------------------------
# C1 -- the two admin keys
# ---------------------------------------------------------------------------

class TestC1AdminKeys:
    def test_keys_absent_means_rows_off_without_reading_or_error(self, tmp_path):
        f = Fx(tmp_path, admin_map(allowed_orgs=_DROP, row_writers=_DROP))
        f.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        m = f.load()
        assert "AGENT-PR" not in m.repos
        assert m.repos == m.repos_admin == {"PR": REPO, "UMWELT-PR": "example-org/umwelt-repo"}
        assert m.row_report == []

    @pytest.mark.parametrize("drop", ["allowed_orgs", "row_writers"])
    def test_only_one_key_present_means_rows_off(self, tmp_path, drop):
        f = Fx(tmp_path, admin_map(**{drop: _DROP}))
        f.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        m = f.load()
        assert "AGENT-PR" not in m.repos and m.row_report == []

    def test_good_keys_enable_rows(self, fx):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        assert fx.load().repos["AGENT-PR"] == AGENT_REPO

    @pytest.mark.parametrize("bad", [
        "example-org",            # not a list
        [],                       # empty
        [5],                      # non-string element
        [""],                     # empty element
        ["Example-Org"],          # not lower-case
        ["example-org/x"],        # slash in an owner
        {"example-org": 1},       # object instead of list
    ])
    def test_malformed_allowed_orgs_fails_the_whole_map(self, tmp_path, bad):
        f = Fx(tmp_path, admin_map(allowed_orgs=bad))
        with pytest.raises(baton_gate.LoginMapError) as ei:
            f.load()
        assert "allowed_orgs" in str(ei.value)

    @pytest.mark.parametrize("bad", [
        ["agent-a", 40001],                 # not an object
        {"agent-a": "40001"},               # uid as string
        {"agent-a": True},                  # bool is not a uid
        {"agent-a": 0},                     # root
        {"agent-a": -3},                    # not positive
        {"agent-a": 4.5},                   # float
        {"agent-a": 40001, "agent-b": 40001},   # not unique
        {"agent-a": ME},                    # equals an admin uid
        {"": 40001},                        # empty agent
        {"agent/a": 40001},                 # not a file-name-safe agent
        {"Agent-A": 40001, "agent-a": 40002},   # same agent twice (case-insensitive)
    ])
    def test_malformed_row_writers_fails_the_whole_map(self, tmp_path, bad):
        f = Fx(tmp_path, admin_map(row_writers=bad))
        with pytest.raises(baton_gate.LoginMapError) as ei:
            f.load()
        assert "row_writers" in str(ei.value)

    def test_bad_key_does_not_load_admin_rows_either(self, tmp_path):
        f = Fx(tmp_path, admin_map(allowed_orgs=[]))
        with pytest.raises(baton_gate.LoginMapError):
            f.load()


# ---------------------------------------------------------------------------
# C2 -- the rows dir is derived
# ---------------------------------------------------------------------------

class TestC2DerivedDir:
    def test_only_the_dir_beside_the_map_is_read(self, fx):
        other = fx.tmp / "elsewhere.d"
        other.mkdir()
        (other / "agent-a.jsonl").write_text(row("AGENT-PR", AGENT_REPO) + "\n")
        fx.mkdir()
        assert "AGENT-PR" not in fx.load().repos

    def test_a_configured_dir_key_in_the_map_is_ignored(self, tmp_path):
        f = Fx(tmp_path, admin_map(rows_dir=str(tmp_path / "evil.d")))
        evil = tmp_path / "evil.d"
        evil.mkdir()
        (evil / "agent-a.jsonl").write_text(row("AGENT-PR", AGENT_REPO) + "\n")
        assert "AGENT-PR" not in f.load().repos

    def test_missing_rows_dir_is_no_rows_and_no_error(self, fx):
        m = fx.load()
        assert m.repos == m.repos_admin and m.row_report == []

    def test_rows_dir_that_is_a_symlink_skips_all_agent_rows_and_reports(self, fx):
        real = fx.tmp / "real.d"
        real.mkdir()
        (real / "agent-a.jsonl").write_text(row("AGENT-PR", AGENT_REPO) + "\n")
        os.symlink(real, fx.rows_dir)
        m = fx.load()
        assert "AGENT-PR" not in m.repos and m.repos == m.repos_admin
        assert "baton-repos.d" in reasons(m)

    def test_rows_dir_group_writable_skips_all_agent_rows(self, fx):
        fx.mkdir(mode=0o775)
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        m = fx.load()
        assert "AGENT-PR" not in m.repos and "writable" in reasons(m)
        assert m.repos == m.repos_admin


# ---------------------------------------------------------------------------
# C3 -- per-file trust on one fd
# ---------------------------------------------------------------------------

class TestC3FileTrust:
    GOOD = [row("AGENT-PR", AGENT_REPO)]

    def _two_files(self, fx, **bad_kw):
        """agent-a.jsonl gets bad_kw; agent-b.jsonl is good. The bad one must not
        take the good one, or the admin rows, down."""
        fx.put("agent-b.jsonl", [row("B-PR", "example-org/b-repo")], uid=UID_B)
        return fx.put("agent-a.jsonl", self.GOOD, **bad_kw)

    def _assert_only_a_refused(self, fx, needle):
        m = fx.load()
        assert "AGENT-PR" not in m.repos
        assert m.repos["B-PR"] == "example-org/b-repo"
        assert m.repos["PR"] == REPO and m.repos_admin == {
            "PR": REPO, "UMWELT-PR": "example-org/umwelt-repo"}
        assert needle in reasons(m), reasons(m)
        assert "agent-a.jsonl" in reasons(m)

    def test_good_file_loads(self, fx):
        fx.put("agent-a.jsonl", self.GOOD)
        m = fx.load()
        assert m.repos["AGENT-PR"] == AGENT_REPO and m.row_report == []

    def test_symlink_leaf_is_refused(self, fx):
        fx.put("agent-b.jsonl", [row("B-PR", "example-org/b-repo")], uid=UID_B)
        real = fx.put("real.jsonl.tmp", self.GOOD)
        fx.rows_dir.joinpath("agent-a.jsonl").symlink_to(real)
        m = fx.load()
        assert "AGENT-PR" not in m.repos and m.repos["B-PR"] == "example-org/b-repo"
        assert "symlink" in reasons(m)

    def test_fifo_is_refused_without_blocking(self, fx):
        fx.put("agent-b.jsonl", [row("B-PR", "example-org/b-repo")], uid=UID_B)
        fx.mkdir()
        os.mkfifo(fx.rows_dir / "agent-a.jsonl")
        with deadline():
            m = fx.load()
        assert "AGENT-PR" not in m.repos and m.repos["B-PR"] == "example-org/b-repo"
        assert "regular" in reasons(m)

    def test_subdirectory_is_refused(self, fx):
        fx.mkdir()
        (fx.rows_dir / "agent-a.jsonl").mkdir()
        assert "regular" in reasons(fx.load())

    @pytest.mark.parametrize("mode, label", [(0o664, "group"), (0o646, "world")])
    def test_group_or_world_writable_is_refused(self, fx, mode, label):
        self._two_files(fx, mode=mode)
        self._assert_only_a_refused(fx, "writable")

    def test_missing_append_flag_is_refused(self, fx):
        self._two_files(fx, flags=FLAGS_PLAIN)
        self._assert_only_a_refused(fx, "append")

    def test_other_flags_without_append_bit_are_refused(self, fx):
        self._two_files(fx, flags=0x80010)  # another attribute bit, not append
        self._assert_only_a_refused(fx, "append")

    def test_uid_not_in_row_writers_is_refused(self, fx):
        self._two_files(fx, uid=49999)
        self._assert_only_a_refused(fx, "uid")

    def test_admin_uid_owner_is_refused_even_though_trusted_elsewhere(self, fx):
        self._two_files(fx, uid=ME)
        self._assert_only_a_refused(fx, "uid")

    def test_file_name_must_equal_the_uids_agent(self, fx):
        # agent-b's uid owns a file named agent-a.jsonl
        self._two_files(fx, uid=UID_B)
        # agent-b.jsonl (also uid B) is fine; agent-a.jsonl (uid B) is not.
        self._assert_only_a_refused(fx, "name")

    def test_wrong_extension_is_refused(self, fx):
        fx.put("agent-a.txt", self.GOOD)
        m = fx.load()
        assert "AGENT-PR" not in m.repos and "name" in reasons(m)

    def test_over_cap_at_stat_time_is_refused(self, fx):
        big = ("x" * 4000 + "\n") * 17  # > 64 KiB of junk lines
        self._two_files(fx, raw=big.encode())
        assert len(big) > 64 * 1024
        self._assert_only_a_refused(fx, "64")

    def test_blank_lines_between_valid_rows_are_skipped_silently(self, fx):
        # seats prove the append flag by appending one newline; those lines stay forever
        raw = (b"\n" + row("A-PR", AGENT_REPO).encode() + b"\n\n   \n\t\n"
               + row("B-PR", OTHER_REPO).encode() + b"\n\n")
        fx.put("agent-a.jsonl", [], raw=raw)
        m = fx.load()
        assert m.repos["A-PR"] == AGENT_REPO and m.repos["B-PR"] == OTHER_REPO
        assert m.row_report == []

    def test_exactly_at_cap_is_read(self, fx):
        pad = b"\n" * (64 * 1024 - len(row("AGENT-PR", AGENT_REPO)) - 1)
        raw = row("AGENT-PR", AGENT_REPO).encode() + b"\n" + pad
        assert len(raw) == 64 * 1024
        fx.put("agent-a.jsonl", [], raw=raw)
        assert fx.load().repos["AGENT-PR"] == AGENT_REPO

    def test_file_that_grows_after_fstat_is_refused_and_read_is_bounded(self, fx):
        p = self._two_files(fx)

        def grow(fd):
            with open(p, "ab") as fh:        # a second fd; the loader's fd is O_RDONLY
                fh.write(b"y" * (200 * 1024))

        fx.after_stat = grow
        m = fx.load()
        assert "AGENT-PR" not in m.repos
        assert m.repos["B-PR"] == "example-org/b-repo" and m.repos["PR"] == REPO
        assert "64" in reasons(m)

    def test_path_swap_after_stat_cannot_change_what_was_verified(self, fx):
        p = fx.put("agent-a.jsonl", self.GOOD)
        evil = fx.tmp / "evil.jsonl"
        evil.write_text(row("EVIL-PR", "example-org/evil") + "\n")

        def swap(fd):
            os.replace(evil, p)              # the path now names different bytes

        fx.after_stat = swap
        m = fx.load()
        assert m.repos.get("AGENT-PR") == AGENT_REPO     # the fd's bytes
        assert "EVIL-PR" not in m.repos

    def test_file_level_failure_never_touches_admin_rows(self, fx):
        self._two_files(fx, flags=FLAGS_PLAIN)
        assert fx.load().repos_admin == {"PR": REPO, "UMWELT-PR": "example-org/umwelt-repo"}


class TestC3ReadErrorsNeverRaise:
    """A bad row file must never raise out of _load_login_map (round 2, item 4)."""

    def _setup(self, fx):
        fx.put("agent-b.jsonl", [row("B-PR", "example-org/b-repo")], uid=UID_B)
        p = fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        return os.stat(p).st_ino

    def _assert_contained(self, fx, m):
        assert "AGENT-PR" not in m.repos
        assert m.repos["B-PR"] == "example-org/b-repo" and m.repos["PR"] == REPO
        assert m.repos_admin == {"PR": REPO, "UMWELT-PR": "example-org/umwelt-repo"}
        assert any(r.file == "agent-a.jsonl" and "boom" in r.reason for r in m.row_report), reasons(m)

    def test_fstat_oserror_is_a_refusal(self, fx):
        bad = self._setup(fx)

        def fstat(fd):
            if os.fstat(fd).st_ino == bad:
                raise OSError(errno.EIO, "boom")
            return fx._fstat(fd)

        self._assert_contained(fx, fx.load(_row_fstat=fstat))

    def test_read_oserror_is_a_refusal(self, fx, monkeypatch):
        bad = self._setup(fx)
        real_read = os.read

        def read(fd, n):
            if os.fstat(fd).st_ino == bad:
                raise OSError(errno.EIO, "boom")
            return real_read(fd, n)

        monkeypatch.setattr(os, "read", read)
        self._assert_contained(fx, fx.load())

    def test_listdir_oserror_is_reported_and_admin_rows_stay(self, fx, monkeypatch):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        real = os.listdir

        def listdir(arg="."):
            if isinstance(arg, int):
                raise OSError(errno.EIO, "listboom")
            return real(arg)

        monkeypatch.setattr(os, "listdir", listdir)
        m = fx.load()
        assert "AGENT-PR" not in m.repos and m.repos == m.repos_admin
        assert "cannot be listed" in reasons(m) and "listboom" in reasons(m)


# ---------------------------------------------------------------------------
# C4 -- row validation
# ---------------------------------------------------------------------------

class TestC4Rows:
    def _one(self, fx, line=None, raw=None):
        if raw is not None:
            fx.put("agent-a.jsonl", [], raw=raw)
        else:
            fx.put("agent-a.jsonl", [line])
        return fx.load()

    def test_line_over_4kib_is_skipped_and_reported(self, fx):
        long_repo = "example-org/" + "r" * 4100
        m = self._one(fx, row("LONG-PR", long_repo))
        assert "LONG-PR" not in m.repos and "4096" in reasons(m)

    def test_line_at_4kib_boundary(self, fx):
        base = row("EDGE-PR", "example-org/" + "r", added_at="")
        pad = "p" * (4096 - len(base))
        line = row("EDGE-PR", "example-org/r", added_at=pad)
        assert len(line.encode()) == 4096
        assert self._one(fx, line).repos["EDGE-PR"] == "example-org/r"

    def test_one_bad_line_does_not_drop_the_good_ones(self, fx):
        raw = b"not json\n" + row("A-PR", AGENT_REPO).encode() + b"\n"
        m = self._one(fx, raw=raw)
        assert m.repos["A-PR"] == AGENT_REPO and len(m.row_report) == 1
        assert m.row_report[0].line == 1

    def test_invalid_utf8_line(self, fx):
        raw = b'{"prefix": "BAD-PR", "repo": "example-org/\xff", "added_at": "x"}\n'
        m = self._one(fx, raw=raw)
        assert "BAD-PR" not in m.repos and "UTF-8" in reasons(m)

    @pytest.mark.parametrize("line", [
        "[1, 2]", '"str"', "null", "42",
        json.dumps({"prefix": "K-PR", "repo": AGENT_REPO}),                       # missing added_at
        json.dumps({"prefix": "K-PR", "repo": AGENT_REPO, "added_at": "x", "x": 1}),  # extra key
        json.dumps({"prefix": 5, "repo": AGENT_REPO, "added_at": "x"}),
        json.dumps({"prefix": "K-PR", "repo": 5, "added_at": "x"}),
        json.dumps({"prefix": "K-PR", "repo": AGENT_REPO, "added_at": 5}),
        '{"prefix": "K-PR", "prefix": "K-PR", "repo": "%s", "added_at": "x"}' % AGENT_REPO,
    ])
    def test_wrong_shape_is_skipped_and_reported(self, fx, line):
        m = self._one(fx, line)
        assert "K-PR" not in m.repos and len(m.row_report) == 1

    @pytest.mark.parametrize("given, want", [
        ("agent-pr", "AGENT-PR"), ("  Agent-PR ", "AGENT-PR"), ("PR1", "PR1"),
        ("A-1B", "A-1B"), ("X.Y_Z-PR", "X.Y_Z-PR"), ("9-PR", "9-PR"),
    ])
    def test_normalizer_accepts_and_uppercases(self, given, want):
        assert baton_gate._normalize_baton_prefix(given) == want

    @pytest.mark.parametrize("bad", [
        "", "   ", "-X", ".X", "A B", "A/B", "A\nB", "é-PR", "\u0130-PR",
        "A-1-B", "A-12", "PR-9001", "A-1-", "a-1-b",
        "\u0131-PR", "\u017f-PR",   # .upper() of these is ASCII 'I' / 'S': ASCII-only upper-casing
        5, None,
    ])
    def test_normalizer_refuses(self, bad):
        assert baton_gate._normalize_baton_prefix(bad) is None

    def test_normalizer_refusal_is_exactly_the_unreachable_class(self):
        # every accepted prefix is reachable: an id <prefix>-<n> splits back to it
        for p in DOC_ADMIN_PREFIXES + ["PR1", "A-1B", "X.Y"]:
            n = baton_gate._normalize_baton_prefix(p)
            assert n is not None
            assert baton_gate._ID_BIND_RE.fullmatch(f"{n}-77").group("prefix").upper() == n

    def test_live_admin_prefixes_all_still_pass(self):
        # The documented admin prefixes; the deployed table carries more (31). The
        # full live list must be run through this function by the admin before rollout.
        for p in DOC_ADMIN_PREFIXES:
            assert baton_gate._normalize_baton_prefix(p) == p

    def test_admin_validation_uses_the_same_normalizer(self, tmp_path):
        bad = tmp_path / "first"
        bad.mkdir()
        with pytest.raises(baton_gate.LoginMapError):
            Fx(bad, admin_map(repos={"PR": REPO, "A-1-B": REPO})).load()
        sub = tmp_path / "second"
        sub.mkdir()
        assert Fx(sub, admin_map(repos={"pr": REPO})).load().repos == {"PR": REPO}

    @pytest.mark.parametrize("repo", [
        "example-org/a/b", "example-org", "example-org/", "/x", "example-org/..",
        "örg/repo", "example-org/rëpo", "example-org/a b", "example-org/\u212a",   # U+212A lower-cases to ASCII k
        "other-org/repo",           # owner not in allowed_orgs
        "example-org2/repo",
    ])
    def test_bad_repo_is_refused(self, fx, repo):
        m = self._one(fx, row("R-PR", repo))
        assert "R-PR" not in m.repos and len(m.row_report) == 1

    def test_repo_is_stripped_and_lowercased(self, fx):
        m = self._one(fx, row("R-PR", "  Example-Org/Agent-Repo "))
        assert m.repos["R-PR"] == "example-org/agent-repo"

    def test_prefix_already_in_admin_rows_is_refused_and_reported(self, fx):
        m = self._one(fx, row("pr", AGENT_REPO))
        assert m.repos["PR"] == REPO and "admin" in reasons(m)
        assert m.repos_admin["PR"] == REPO

    def test_within_one_file_the_earlier_line_wins_later_duplicates_reported(self, fx):
        raw = "\n".join([row("D-PR", AGENT_REPO), row("d-pr", OTHER_REPO),
                         row("D-PR", AGENT_REPO)]).encode() + b"\n"
        m = self._one(fx, raw=raw)
        assert m.repos["D-PR"] == AGENT_REPO
        assert [r.line for r in m.row_report] == [2, 3]

    def test_added_at_never_orders_anything(self, fx):
        raw = "\n".join([row("D-PR", AGENT_REPO, "2030-01-01T00:00:00Z"),
                         row("D-PR", OTHER_REPO, "1999-01-01T00:00:00Z")]).encode() + b"\n"
        assert self._one(fx, raw=raw).repos["D-PR"] == AGENT_REPO

    def test_cross_file_same_repo_is_fine(self, fx):
        fx.put("agent-a.jsonl", [row("S-PR", AGENT_REPO)])
        fx.put("agent-b.jsonl", [row("S-PR", AGENT_REPO)], uid=UID_B)
        m = fx.load()
        assert m.repos["S-PR"] == AGENT_REPO and m.row_report == []

    @pytest.mark.parametrize("first, second", [("agent-a", "agent-b"), ("agent-b", "agent-a")])
    def test_cross_file_conflict_is_refused_whatever_the_file_order(self, fx, first, second):
        uid = {"agent-a": UID_A, "agent-b": UID_B}
        # the file whose row is OLDER by added_at is also varied by the parametrization
        fx.put(f"{first}.jsonl", [row("C-PR", AGENT_REPO, "2020-01-01T00:00:00Z")], uid=uid[first])
        fx.put(f"{second}.jsonl", [row("C-PR", OTHER_REPO, "2030-01-01T00:00:00Z")], uid=uid[second])
        m = fx.load()
        assert "C-PR" not in m.repos
        assert "conflict" in reasons(m)
        assert {r.file for r in m.row_report if "conflict" in r.reason} == {"agent-a.jsonl", "agent-b.jsonl"}

    def test_conflict_stays_refused_for_other_prefixes_unaffected(self, fx):
        fx.put("agent-a.jsonl", [row("C-PR", AGENT_REPO), row("OK-PR", AGENT_REPO)])
        fx.put("agent-b.jsonl", [row("C-PR", OTHER_REPO)], uid=UID_B)
        m = fx.load()
        assert "C-PR" not in m.repos and m.repos["OK-PR"] == AGENT_REPO

    def test_admin_adding_a_row_resolves_a_conflict(self, fx):
        fx.put("agent-a.jsonl", [row("C-PR", AGENT_REPO)])
        fx.put("agent-b.jsonl", [row("C-PR", OTHER_REPO)], uid=UID_B)
        assert "C-PR" not in fx.load().repos
        fx.set_map(admin_map(repos={"PR": REPO, "C-PR": REPO}))
        m = fx.load()
        assert m.repos["C-PR"] == REPO and m.repos_admin["C-PR"] == REPO

    def test_a_refused_duplicate_within_a_file_does_not_create_a_cross_file_conflict(self, fx):
        # agent-a's SECOND line (a different repo) lost inside its own file, so the
        # prefix has ONE accepted repo from agent-a, and agent-b agrees with it.
        fx.put("agent-a.jsonl", [row("D-PR", AGENT_REPO), row("D-PR", OTHER_REPO)])
        fx.put("agent-b.jsonl", [row("D-PR", AGENT_REPO)], uid=UID_B)
        assert fx.load().repos["D-PR"] == AGENT_REPO


# ---------------------------------------------------------------------------
# C5 / C6 -- the result and the consumers in this module
# ---------------------------------------------------------------------------

class TestC5Result:
    def test_class_level_defaults_are_immutable(self):
        with pytest.raises(TypeError):
            baton_gate.LoginMap.repos["X-PR"] = REPO
        with pytest.raises(TypeError):
            baton_gate.LoginMap.repos_admin["X-PR"] = REPO
        assert not hasattr(baton_gate.LoginMap.row_report, "append")
        bare = baton_gate.LoginMap()
        assert bare.repos.get("PR") is None and bare.repos_admin.get("PR") is None
        assert list(bare.row_report) == []

    def test_result_is_still_the_agent_map_dict(self, fx):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        m = fx.load()
        assert m == {"example-agent-a": ["example-gh-a"], "example-agent-b": ["example-gh-b"]}
        assert m.repos["AGENT-PR"] == AGENT_REPO and "AGENT-PR" not in m.repos_admin

    def test_two_loads_do_not_share_state(self, fx):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        a = fx.load()
        (fx.rows_dir / "agent-a.jsonl").unlink()
        b = fx.load()
        assert "AGENT-PR" in a.repos and "AGENT-PR" not in b.repos
        assert b.row_report == [] and a.repos is not b.repos


class TestC6ConsumersHere:
    def _cfg(self, fx):
        return {"path": str(fx.map_path), "admin_uids": (ME,), "trust_anchor": str(fx.tmp)}

    @pytest.fixture(autouse=True)
    def _seams(self, fx, monkeypatch):
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)

    def test_bound_repo_sees_an_agent_row(self, fx):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        assert baton_gate.bound_repo("AGENT-PR-77", self._cfg(fx)) == AGENT_REPO
        assert baton_gate.bound_repo("PR-77", self._cfg(fx)) == REPO
        assert baton_gate.bound_repo("NOPE-PR-77", self._cfg(fx)) is None

    def test_bound_repo_ignores_a_conflicted_prefix(self, fx):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        fx.put("agent-b.jsonl", [row("AGENT-PR", OTHER_REPO)], uid=UID_B)
        assert baton_gate.bound_repo("AGENT-PR-77", self._cfg(fx)) is None

    def _advance_off(self, fx, anchor):
        fields = {"github": anchor, "status": "in-progress", "phase": "peer",
                  "turn": "example-agent-b", "colleague": "example-agent-b",
                  "author": "example-agent-a", "participants": "[example-agent-a, example-agent-b, seat]"}
        return baton_gate.advance_gate(
            "AGENT-PR-77", fields, "", "seat", self._cfg(fx), github_off=True,
            off_texts={"detail": "d", "warning": "w", "log_note": "l"},
            warn=lambda *a, **k: None)

    def test_advance_gate_off_branch_binds_against_the_merged_table(self, fx, monkeypatch):
        monkeypatch.setattr(baton_gate, "_is_maintainer_flip", lambda *a, **k: True)
        monkeypatch.setattr(baton_gate, "_is_legacy_pool_sentinel", lambda *a, **k: False)
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        ok, ticket = self._advance_off(fx, f"pr/{AGENT_REPO}/77")
        assert ok is None and ticket["repo"] == AGENT_REPO
        bad, _ = self._advance_off(fx, f"pr/{OTHER_REPO}/77")
        assert bad is not None and bad[1] == 422 and AGENT_REPO in bad[0]
        unq, t2 = self._advance_off(fx, "pr/77")      # derived from the agent row
        assert unq is None and t2["repo"] == AGENT_REPO


# ---------------------------------------------------------------------------
# C7 / C9 -- the writer
# ---------------------------------------------------------------------------

class TestC7Writer:
    @pytest.fixture
    def wfx(self, fx):
        fx.put("agent-a.jsonl", [row("OLD-PR", AGENT_REPO)])
        return fx

    def _write(self, fx, prefix="NEW-PR", repo=AGENT_REPO, agent="agent-a", **kw):
        kw.setdefault("now", NOW)
        kw.setdefault("extra_trusted_uids", (ME,))
        kw.setdefault("_row_fstat", fx._fstat)
        kw.setdefault("_row_flags", fx._flags)
        return baton_gate.append_agent_repo_row(str(fx.map_path), agent, prefix, repo, **kw)

    def test_appends_exactly_one_line_and_keeps_old_content(self, wfx):
        p = wfx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        self._write(wfx, " new-pr ", "Example-Org/Agent-Repo")
        after = p.read_bytes()
        assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
        rec = json.loads(after[len(before):].decode())
        assert set(rec) == {"prefix", "repo", "added_at"}
        assert rec["prefix"] == "NEW-PR" and rec["repo"] == "example-org/agent-repo"
        assert isinstance(rec["added_at"], str) and rec["added_at"]

    def test_one_o_append_open_and_one_write(self, wfx, monkeypatch):
        opens, writes = [], []
        real_open, real_write = os.open, os.write

        def spy_open(path, flags, *a, **k):
            opens.append((os.fspath(path), flags))
            return real_open(path, flags, *a, **k)

        def spy_write(fd, data):
            writes.append(bytes(data))
            return real_write(fd, data)

        monkeypatch.setattr(os, "open", spy_open)
        monkeypatch.setattr(os, "write", spy_write)
        self._write(wfx)
        target = [fl for p, fl in opens if p.endswith("agent-a.jsonl")]
        assert target and all(fl & os.O_APPEND for fl in target)
        assert all(not (fl & (os.O_TRUNC | os.O_CREAT)) for fl in target)
        assert all(fl & os.O_NOFOLLOW for fl in target)
        assert len(writes) == 1 and writes[0].endswith(b"\n") and writes[0].count(b"\n") == 1

    def test_no_github_call(self, wfx, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("repo-add must not spawn a process")
        monkeypatch.setattr(subprocess, "run", boom)
        monkeypatch.setattr(subprocess, "Popen", boom)
        self._write(wfx)

    def test_round_trip_through_the_loader(self, wfx):
        self._write(wfx, "new-pr", AGENT_REPO)
        assert wfx.load().repos["NEW-PR"] == AGENT_REPO

    @pytest.mark.parametrize("prefix, repo, needle", [
        ("", AGENT_REPO, "prefix"),
        ("A-1-B", AGENT_REPO, "prefix"),
        ("PR", AGENT_REPO, "admin"),                    # admin prefix
        ("pr", AGENT_REPO, "admin"),
        ("OLD-PR", AGENT_REPO, "already"),               # earlier row in my own file
        ("X-PR", "other-org/r", "allowed_orgs"),
        ("X-PR", "example-org/a/b", "repo"),
        ("X-PR", "örg/r", "repo"),
    ])
    def test_refusals_write_nothing(self, wfx, prefix, repo, needle):
        p = wfx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        with pytest.raises(baton_gate.RepoRowError) as ei:
            self._write(wfx, prefix, repo)
        assert needle in str(ei.value)
        assert p.read_bytes() == before

    def test_rows_off_refuses(self, tmp_path):
        f = Fx(tmp_path, admin_map(allowed_orgs=_DROP, row_writers=_DROP))
        f.put("agent-a.jsonl", [])
        with pytest.raises(baton_gate.RepoRowError) as ei:
            baton_gate.append_agent_repo_row(str(f.map_path), "agent-a", "X-PR", AGENT_REPO)
        assert "off" in str(ei.value).lower()

    def test_missing_file_is_refused_not_created(self, fx):
        fx.mkdir()
        with pytest.raises(baton_gate.RepoRowError):
            baton_gate.append_agent_repo_row(str(fx.map_path), "agent-a", "X-PR", AGENT_REPO)
        assert not (fx.rows_dir / "agent-a.jsonl").exists()

    def test_symlinked_file_is_refused(self, fx):
        real = fx.tmp / "victim"
        real.write_text("")
        fx.mkdir()
        (fx.rows_dir / "agent-a.jsonl").symlink_to(real)
        with pytest.raises(baton_gate.RepoRowError):
            self._write(fx)
        assert real.read_text() == ""

    @pytest.mark.parametrize("agent", ["../x", "a/b", "", "Agent-A "])
    def test_agent_name_is_not_a_path(self, wfx, agent):
        with pytest.raises(baton_gate.RepoRowError):
            self._write(wfx, agent=agent)

    # -- round 2, items 1 and 2: glue and size -----------------------------

    @staticmethod
    def _line(prefix="NEW-PR", repo=AGENT_REPO) -> bytes:
        return (json.dumps({"prefix": prefix, "repo": repo,
                            "added_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ")},
                           separators=(",", ":")) + "\n").encode()

    def test_unterminated_last_line_gets_a_leading_newline_in_the_same_write(self, fx, monkeypatch):
        fx.put("agent-a.jsonl", [], raw=row("OLD-PR", AGENT_REPO).encode())   # no trailing "\n"
        writes = []
        real_write = os.write

        def spy(fd, data):
            writes.append(bytes(data))
            return real_write(fd, data)

        monkeypatch.setattr(os, "write", spy)
        self._write(fx)
        assert len(writes) == 1 and writes[0].startswith(b"\n") and writes[0].count(b"\n") == 2
        m = fx.load()
        assert m.repos["OLD-PR"] == AGENT_REPO and m.repos["NEW-PR"] == AGENT_REPO
        assert m.row_report == []

    def test_terminated_file_gets_no_extra_newline(self, wfx):
        p = wfx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        self._write(wfx)
        assert p.read_bytes() == before + self._line()

    CAP = 64 * 1024

    @pytest.mark.parametrize("slack, ok", [(0, True), (1, True), (-1, False)])
    def test_size_boundary_with_a_terminated_file(self, fx, slack, ok):
        line = self._line()
        # existing + line == CAP - slack  (slack -1  =>  one byte over)
        raw = b"\n" * (self.CAP - len(line) - slack)
        p = fx.put("agent-a.jsonl", [], raw=raw)
        if ok:
            self._write(fx)
            assert p.read_bytes() == raw + line and len(p.read_bytes()) <= self.CAP
            assert fx.load().repos["NEW-PR"] == AGENT_REPO
        else:
            with pytest.raises(baton_gate.RepoRowError) as ei:
                self._write(fx)
            assert "64" in str(ei.value) and p.read_bytes() == raw

    @pytest.mark.parametrize("slack, ok", [(0, True), (-1, False)])
    def test_size_boundary_counts_the_leading_newline(self, fx, slack, ok):
        line = self._line()
        old = row("OLD-PR", AGENT_REPO).encode()
        # existing (unterminated) + "\n" + line == CAP - slack
        raw = b"\n" * (self.CAP - len(line) - 1 - len(old) - slack) + old
        p = fx.put("agent-a.jsonl", [], raw=raw)
        if ok:
            self._write(fx)
            assert len(p.read_bytes()) == self.CAP
            assert fx.load().repos["NEW-PR"] == AGENT_REPO
        else:
            with pytest.raises(baton_gate.RepoRowError):
                self._write(fx)
            assert p.read_bytes() == raw

    def test_existing_file_already_over_the_cap_is_refused(self, fx):
        raw = b"\n" * (self.CAP + 10)
        p = fx.put("agent-a.jsonl", [], raw=raw)
        with pytest.raises(baton_gate.RepoRowError):
            self._write(fx)
        assert p.read_bytes() == raw

    # -- round 2, item 3: the writer's own file-level checks ----------------

    def _refused_and_untouched(self, fx, monkeypatch, *, needle=None, **kw):
        p = fx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        writes = []
        real_write = os.write
        monkeypatch.setattr(os, "write", lambda fd, d: writes.append(d) or real_write(fd, d))
        with pytest.raises(baton_gate.RepoRowError) as ei:
            self._write(fx, **kw)
        assert "admin must fix" in str(ei.value) or "row_writers" in str(ei.value), str(ei.value)
        if needle:
            assert needle in str(ei.value), str(ei.value)
        assert writes == [] and p.read_bytes() == before

    @pytest.mark.parametrize("mode", [0o664, 0o646])
    def test_group_or_world_writable_file_is_refused(self, wfx, monkeypatch, mode):
        os.chmod(wfx.rows_dir / "agent-a.jsonl", mode)
        self._refused_and_untouched(wfx, monkeypatch, needle="writable")

    def test_owner_uid_must_be_the_agents_row_writers_uid(self, wfx, monkeypatch):
        wfx.uid_of_ino[os.stat(wfx.rows_dir / "agent-a.jsonl").st_ino] = UID_B
        self._refused_and_untouched(wfx, monkeypatch, needle="uid")

    def test_unmapped_owner_uid_is_refused(self, wfx, monkeypatch):
        wfx.uid_of_ino[os.stat(wfx.rows_dir / "agent-a.jsonl").st_ino] = 49999
        self._refused_and_untouched(wfx, monkeypatch, needle="uid")

    def test_missing_append_flag_is_refused(self, wfx, monkeypatch):
        wfx.flags_of_ino[os.stat(wfx.rows_dir / "agent-a.jsonl").st_ino] = FLAGS_PLAIN
        self._refused_and_untouched(wfx, monkeypatch, needle="append")

    def test_non_regular_file_is_refused(self, wfx, monkeypatch):
        def fstat(fd):
            st = wfx._fstat(fd)
            st.st_mode = stat.S_IFIFO | 0o644
            return st
        self._refused_and_untouched(wfx, monkeypatch, needle="regular", _row_fstat=fstat)

    def test_rows_dir_group_writable_is_refused(self, wfx, monkeypatch):
        os.chmod(wfx.rows_dir, 0o775)
        self._refused_and_untouched(wfx, monkeypatch, needle="writable")

    def test_rows_dir_owned_by_an_untrusted_uid_is_refused(self, wfx, monkeypatch):
        # no admin uid named: the test user is neither root nor trusted
        self._refused_and_untouched(wfx, monkeypatch, needle="owner", extra_trusted_uids=())

    def test_writer_uses_the_module_seams_by_default(self, wfx, monkeypatch):
        monkeypatch.setattr(baton_gate, "_row_fd_flags", lambda fd: FLAGS_PLAIN)
        p = wfx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        with pytest.raises(baton_gate.RepoRowError):
            baton_gate.append_agent_repo_row(
                str(wfx.map_path), "agent-a", "NEW-PR", AGENT_REPO, now=NOW,
                extra_trusted_uids=(ME,), _row_fstat=wfx._fstat)
        assert p.read_bytes() == before

    def test_agent_not_in_row_writers_is_refused(self, wfx):
        wfx.put("agent-c.jsonl", [])
        p = wfx.rows_dir / "agent-c.jsonl"
        with pytest.raises(baton_gate.RepoRowError) as ei:
            self._write(wfx, agent="agent-c")
        assert "not in the admin map's 'row_writers'" in str(ei.value) and p.read_bytes() == b""

    # -- round 2, item 5: the remaining writer guards -----------------------

    def test_line_longer_than_4kib_is_refused(self, wfx):
        p = wfx.rows_dir / "agent-a.jsonl"
        before = p.read_bytes()
        with pytest.raises(baton_gate.RepoRowError) as ei:
            self._write(wfx, "BIG-PR", "example-org/" + "r" * 4100)
        assert "4096" in str(ei.value) and p.read_bytes() == before

    def test_short_write_is_an_error(self, wfx, monkeypatch):
        real_write = os.write
        monkeypatch.setattr(os, "write", lambda fd, d: real_write(fd, d[:-1]) if len(d) > 1 else 0)
        with pytest.raises(baton_gate.RepoRowError) as ei:
            self._write(wfx)
        assert "short write" in str(ei.value)

    def test_c9_admin_file_bytes_unchanged_by_load_and_by_writer(self, wfx):
        p = wfx.map_path
        digest = lambda: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
        st0, d0 = os.stat(p), digest()
        wfx.load()
        self._write(wfx)
        wfx.load()
        st1 = os.stat(p)
        assert digest() == d0 and st1.st_mtime_ns == st0.st_mtime_ns and st1.st_ino == st0.st_ino


class TestC7Cli:
    @pytest.fixture(autouse=True)
    def _window(self, isolate_hook_loads):
        yield

    def _baton(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("baton_cli_5025", _ROOT / "src/engram/tools/baton.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_subcommand_exists_and_help_states_the_v1_limits(self, capsys):
        b = self._baton()
        parser = b.build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["repo-add", "--help"])
        out = capsys.readouterr().out
        assert "PREFIX" in out and "owner/repo" in out
        assert "local" in out.lower() and "off-host" in out.lower()
        assert "no GitHub" in out or "No GitHub" in out

    def test_cmd_appends_for_the_invoking_agent(self, fx, monkeypatch, capsys):
        fx.put("agent-a.jsonl", [])
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", str(ME))
        b = self._baton()
        args = b.build_parser().parse_args(
            ["repo-add", "cli-pr", AGENT_REPO, "--login-map", str(fx.map_path)])
        b.cmd_repo_add(args, {}, "agent-a", client=None)
        assert fx.load().repos["CLI-PR"] == AGENT_REPO
        out = capsys.readouterr().out
        assert "CLI-PR" in out
        assert "may conflict" in out   # the writer cannot see other agents' files

    def test_cmd_refusal_exits_validation_and_writes_nothing(self, fx, monkeypatch, capsys):
        p = fx.put("agent-a.jsonl", [])
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", str(ME))
        b = self._baton()
        args = b.build_parser().parse_args(
            ["repo-add", "PR", AGENT_REPO, "--login-map", str(fx.map_path)])
        with pytest.raises(SystemExit) as ei:
            b.cmd_repo_add(args, {}, "agent-a", client=None)
        assert ei.value.code == b.EXIT_VALIDATION and p.read_bytes() == b""
        assert "admin" in capsys.readouterr().err

    def test_cmd_without_a_map_path_refuses(self, monkeypatch, capsys):
        monkeypatch.delenv("ENGRAM_BATON_LOGIN_MAP", raising=False)
        b = self._baton()
        args = b.build_parser().parse_args(["repo-add", "X-PR", AGENT_REPO])
        with pytest.raises(SystemExit) as ei:
            b.cmd_repo_add(args, {}, "agent-a", client=None)
        assert ei.value.code == b.EXIT_VALIDATION

    def test_cmd_without_admin_uids_refuses_an_untrusted_dir_owner(self, fx, monkeypatch, capsys):
        p = fx.put("agent-a.jsonl", [])
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)
        monkeypatch.delenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", raising=False)
        b = self._baton()
        args = b.build_parser().parse_args(
            ["repo-add", "cli-pr", AGENT_REPO, "--login-map", str(fx.map_path)])
        with pytest.raises(SystemExit) as ei:
            b.cmd_repo_add(args, {}, "agent-a", client=None)
        assert ei.value.code == b.EXIT_VALIDATION and p.read_bytes() == b""
        assert "admin must fix" in capsys.readouterr().err

    def test_admin_uid_option_names_the_trusted_uid(self, fx, monkeypatch):
        fx.put("agent-a.jsonl", [])
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)
        monkeypatch.delenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", raising=False)
        b = self._baton()
        args = b.build_parser().parse_args(
            ["repo-add", "cli-pr", AGENT_REPO, "--login-map", str(fx.map_path),
             "--admin-uid", str(ME)])
        b.cmd_repo_add(args, {}, "agent-a", client=None)
        assert fx.load().repos["CLI-PR"] == AGENT_REPO


# ---------------------------------------------------------------------------
# #5354 -- consumer-level admin-wins, and the read-only `baton repo-list` verb
# ---------------------------------------------------------------------------

class TestAdminWinsAtConsumers:
    """An agent row naming an admin prefix with another repo changes nothing a
    consumer answers."""

    @pytest.fixture(autouse=True)
    def _setup(self, fx, monkeypatch):
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)
        monkeypatch.setattr(baton_gate, "_is_maintainer_flip", lambda *a, **k: True)
        monkeypatch.setattr(baton_gate, "_is_legacy_pool_sentinel", lambda *a, **k: False)
        self.asked = []

        def ci(number, repo):
            self.asked.append(repo)
            return ("green", "stub")

        def approval(number, repo, login):
            self.asked.append(repo)
            return ("approved_current", "stub")

        monkeypatch.setattr(baton_gate, "_pr_ci_state", ci)
        monkeypatch.setattr(baton_gate, "_reviewer_approval_state", approval)
        fx.put("agent-a.jsonl", [row("PR", OTHER_REPO)])

    def _cfg(self, fx):
        return {"path": str(fx.map_path), "admin_uids": (ME,), "trust_anchor": str(fx.tmp)}

    def _advance(self, fx, anchor, github_off):
        fields = {"github": anchor, "status": "in-progress", "phase": "peer",
                  "turn": "example-agent-b", "colleague": "example-agent-b",
                  "author": "example-agent-a", "participants": "[example-agent-a, example-agent-b, seat]"}
        return baton_gate.advance_gate(
            "PR-77", fields, "", "seat", self._cfg(fx), github_off=github_off,
            off_texts={"detail": "d", "warning": "w", "log_note": "l"},
            warn=lambda *a, **k: None)

    def test_bound_repo_answers_with_the_admin_repo(self, fx):
        assert baton_gate.bound_repo("PR-77", self._cfg(fx)) == REPO

    @pytest.mark.parametrize("github_off", [True, False])
    def test_advance_gate_accepts_the_admin_anchor(self, fx, github_off):
        for anchor in (f"pr/{REPO}/77", "pr/77"):
            refusal, ticket = self._advance(fx, anchor, github_off)
            assert refusal is None and ticket["repo"] == REPO
        assert set(self.asked) == (set() if github_off else {REPO})

    @pytest.mark.parametrize("github_off", [True, False])
    def test_advance_gate_refuses_the_agent_rows_repo(self, fx, github_off):
        refusal, ticket = self._advance(fx, f"pr/{OTHER_REPO}/77", github_off)
        assert ticket is None and refusal[1] == 422
        assert f"pr/{REPO}/77" in refusal[0]
        assert self.asked == []


class TestRepoList:
    """Contract of `baton repo-list` (read-only)."""

    @pytest.fixture(autouse=True)
    def _window(self, isolate_hook_loads):
        yield

    @pytest.fixture(autouse=True)
    def _env(self, fx, monkeypatch):
        monkeypatch.delenv("ENGRAM_BATON_LOGIN_MAP", raising=False)
        monkeypatch.delenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", raising=False)
        monkeypatch.setattr(baton_gate, "_row_fd_fstat", fx._fstat)
        monkeypatch.setattr(baton_gate, "_row_fd_flags", fx._flags)

    def _baton(self, fx, monkeypatch):
        import importlib.util
        spec = importlib.util.spec_from_file_location("baton_cli_5354", _ROOT / "src/engram/tools/baton.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # The tests cannot make "/.../tmp" trusted: root the walk at the scratch dir.
        real = mod._load_login_map
        monkeypatch.setattr(
            mod, "_load_login_map",
            lambda path, **kw: real(path, trust_anchor=str(fx.tmp), **kw))
        return mod

    def _run(self, fx, monkeypatch, *extra, path=None, uid=True):
        b = self._baton(fx, monkeypatch)
        argv = ["repo-list", "--login-map", str(path or fx.map_path)]
        if uid:
            argv += ["--admin-uid", str(ME)]
        args = b.build_parser().parse_args(argv + list(extra))
        b.cmd_repo_list(args, {}, "agent-a", client=None)

    def _fails(self, fx, monkeypatch, capsys, **kw):
        with pytest.raises(SystemExit) as ei:
            self._run(fx, monkeypatch, **kw)
        out, err = capsys.readouterr()
        assert ei.value.code not in (0, None)
        assert out == ""
        assert err.startswith("baton repo-list: ") and err.count("\n") == 1
        return err

    def test_lists_every_effective_prefix_with_repo_and_source(self, fx, monkeypatch, capsys):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO)])
        self._run(fx, monkeypatch)      # returns: exit 0
        lines = capsys.readouterr().out.splitlines()
        assert f"PR\t{REPO}\tadmin" in lines
        assert "UMWELT-PR\texample-org/umwelt-repo\tadmin" in lines
        assert f"AGENT-PR\t{AGENT_REPO}\tagent" in lines
        assert "refused\tnone" in lines

    def test_refused_rows_and_files_carry_file_line_and_reason(self, fx, monkeypatch, capsys):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO), row("PR", OTHER_REPO)])
        fx.put("agent-b.jsonl", [row("B-PR", AGENT_REPO)], uid=UID_B, flags=FLAGS_PLAIN)
        self._run(fx, monkeypatch)      # refused rows do not change the exit code
        lines = capsys.readouterr().out.splitlines()
        refused = [ln.split("\t") for ln in lines if ln.startswith("refused\t")]
        assert len(refused) == 2
        assert refused[0][1:3] == ["agent-a.jsonl", "2"] and "admin row" in refused[0][3]
        assert refused[1][1:3] == ["agent-b.jsonl", "-"] and "append-only" in refused[1][3]
        assert "refused\tnone" not in lines
        assert f"PR\t{REPO}\tadmin" in lines

    def test_conflicted_prefix_is_not_listed_as_effective(self, fx, monkeypatch, capsys):
        fx.put("agent-a.jsonl", [row("C-PR", AGENT_REPO)])
        fx.put("agent-b.jsonl", [row("C-PR", OTHER_REPO)], uid=UID_B)
        self._run(fx, monkeypatch)
        out = capsys.readouterr().out
        assert not any(ln.startswith("C-PR\t") for ln in out.splitlines())
        assert sum(ln.startswith("refused\t") and "\tconflict:" in ln for ln in out.splitlines()) == 2

    def test_rows_off_is_said(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "off").mkdir()
        f = Fx(tmp_path / "off", admin_map(allowed_orgs=_DROP, row_writers=_DROP))
        self._run(f, monkeypatch)
        out = capsys.readouterr().out
        assert "agent rows\toff" in out

    def test_says_which_admin_uids_and_caller_uid_it_used(self, fx, monkeypatch, capsys):
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", "40009")
        self._run(fx, monkeypatch)
        out = capsys.readouterr().out
        line = next(ln for ln in out.splitlines() if ln.startswith("admin uids\t"))
        assert str(ME) in line and "40009" in line
        assert f"running as uid\t{ME}" in out.splitlines()
        assert "forum server" in out

    def test_env_supplies_map_and_admin_uids(self, fx, monkeypatch, capsys):
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP", str(fx.map_path))
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", str(ME))
        b = self._baton(fx, monkeypatch)
        b.cmd_repo_list(b.build_parser().parse_args(["repo-list"]), {}, "agent-a", client=None)
        assert f"PR\t{REPO}\tadmin" in capsys.readouterr().out.splitlines()

    def test_no_map_path(self, fx, monkeypatch, capsys):
        b = self._baton(fx, monkeypatch)
        with pytest.raises(SystemExit) as ei:
            b.cmd_repo_list(b.build_parser().parse_args(["repo-list"]), {}, "a", client=None)
        out, err = capsys.readouterr()
        assert ei.value.code == b.EXIT_VALIDATION and out == "" and err.count("\n") == 1

    def test_missing_map_file(self, fx, monkeypatch, capsys):
        self._fails(fx, monkeypatch, capsys, path=fx.cfg / "absent.json")

    def test_invalid_map(self, fx, monkeypatch, capsys):
        fx.set_map("{not json")
        assert "JSON" in self._fails(fx, monkeypatch, capsys)

    def test_untrusted_owner_without_admin_uid(self, fx, monkeypatch, capsys):
        assert "owner uid" in self._fails(fx, monkeypatch, capsys, uid=False)

    def test_non_integer_admin_uid(self, fx, monkeypatch, capsys):
        monkeypatch.setenv("ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS", "root")
        assert "integer" in self._fails(fx, monkeypatch, capsys)

    def test_os_error_while_loading_is_one_line(self, fx, monkeypatch, capsys):
        b = self._baton(fx, monkeypatch)

        def boom(path, **kw):
            raise OSError(errno.EIO, "injected\nerror")

        monkeypatch.setattr(b, "_load_login_map", boom)
        args = b.build_parser().parse_args(["repo-list", "--login-map", str(fx.map_path)])
        with pytest.raises(SystemExit) as ei:
            b.cmd_repo_list(args, {}, "a", client=None)
        out, err = capsys.readouterr()
        assert ei.value.code == b.EXIT_VALIDATION and out == "" and err.count("\n") == 1

    def test_control_characters_in_a_file_name_cannot_forge_a_line(self, fx, monkeypatch, capsys):
        fx.put("x\nPR\tevil.jsonl", [])
        self._run(fx, monkeypatch)
        lines = capsys.readouterr().out.splitlines()
        assert not any(ln.startswith("PR\tevil") for ln in lines)
        assert any(ln.startswith("refused\tx\\nPR\\tevil.jsonl\t-\t") for ln in lines)

    def test_writes_nothing(self, fx, monkeypatch, capsys):
        fx.put("agent-a.jsonl", [row("AGENT-PR", AGENT_REPO), row("PR", OTHER_REPO)])

        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.stat().st_mode,
                             p.read_bytes() if p.is_file() else None)
                    for p in [fx.cfg, *fx.cfg.rglob("*")]}

        before = snapshot()
        self._run(fx, monkeypatch)
        assert snapshot() == before

    def test_main_dispatches_repo_list_without_a_forum(self, fx, monkeypatch, capsys):
        b = self._baton(fx, monkeypatch)
        monkeypatch.setattr(b, "_load_config", lambda: {})
        monkeypatch.setattr(sys, "argv", ["baton", "repo-list", "--login-map",
                                          str(fx.map_path), "--admin-uid", str(ME)])
        b.main()
        assert f"PR\t{REPO}\tadmin" in capsys.readouterr().out.splitlines()
