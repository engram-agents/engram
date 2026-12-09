"""engram-alpha#5105 (follow-up of #5093, part of #2652) -- sweep stale `.engram-cli-owner-*` temp dirs.

After #5093, `engram_backup.py verify <src>` and `dump <src> <out>` copy this home's store into a 0700 temp dir
`.engram-cli-owner-XXXX` under the system temp dir (`tempfile.gettempdir()`, which honours TMPDIR) when
`engramd.engram_backup_cli_reads_via_owner` is ON. A SIGKILL skips the `finally` and leaves that full-store copy
behind. U15 (`backup_knowledge_db.py`) already sweeps its own `.engram-bk-owner-*` dirs; this change moves the sweep
loop into ONE shared helper (`tools/_owner_read.sweep_stale_tmpdirs`), makes U15 call it with byte-identical output
(its own cells are tests/test_backup_owner_snapshot_3872.py C9, unedited), and makes `verify` and `dump` call it.

Contract.

The helper, `sweep_stale_tmpdirs(parent, prefix, max_age_seconds, *, dry_run=False, now=None, uid=None)` ->
`SweepResult(removed, would_remove, error)`; both lists hold `(path, age_seconds)`; `error` is None or
"<ExceptionTypeName>: <message>":

  H1  `parent` is not a directory (absent, a file, a dangling link): empty result, error None, nothing raised.
  H2  an entry whose name does not START with `prefix` (a plain string prefix: not a glob, not a regex) is
      untouched, even when old.
  H3  an entry with the prefix that is a regular file or a symlink (to a dir or not) is untouched; a symlink is
      never followed and its target survives (lstat).
  H4  a real directory with the prefix whose st_uid != uid (default os.getuid()) is untouched.
  H5  a real dir with the prefix, owned, age STRICTLY > max_age_seconds: removed (rmtree) and reported with its
      age; exactly equal is NOT swept (boundary cells at bound and bound + 1 s, with now=).
  H6  age <= bound (a live run's fresh dir): untouched.
  H7  dry_run=True: nothing removed, the dir is listed in would_remove.
  H8  any Exception (scandir denied, lstat raised, rmtree raised) is never raised out: stop at the FIRST failure,
      return what was removed before it and error set; KeyboardInterrupt is never swallowed.
  H10 (round 2) a FileNotFoundError for ONE entry (it vanished before lstat or during rmtree) is skipped and the
      sweep continues with the next entry; every other error (PermissionError included) still stops (H8).
  H9  never touches anything outside `parent` and never recurses into entries that are not swept.

The CLI: ONE call at the START of `_run_on_owner_snapshot`, before the flag is read, before any owner contact and
before this run's own mkdtemp, over tempfile.gettempdir(), prefix `.engram-cli-owner-`, bound 6 h. Prints to
STDERR only: `removed stale CLI owner temp dir: {path} (age {hours:.0f}h)`; on a helper error ONE line
`warning: stale CLI owner temp-dir sweep failed: {error}`.

  S1  verify and dump, flag ON, a stale (7 h) and a fresh (1 min) dir in TMPDIR: the stale one is gone, the fresh
      one survives, the result and stdout are exactly as before.
  S2  the same with the flag OFF or absent (an orphan outlives a flag turned back OFF) and with src_db any other
      file: the stale one is gone too.
  S3  flag ON, owner DOWN (exit 1): the stale dir is already gone (the sweep precedes owner contact); exit code
      and error line exactly as in #5093.
  S4  prefix-exact, real-dirs-only, age-bound through the CLI: an old `.engram-bk-owner-old`, an old regular
      file and an old symlink with the CLI prefix all survive.
  S5  a failing sweep NEVER fails the command: (a) TMPDIR unreadable, (b) a stale dir that cannot be removed:
      exit code and stdout identical to the no-sweep run, ONE warning line on stderr.
  S6  the sweep is strictly BEFORE this run's own mkdtemp (spies record the order), on every path.
  S7  rebuild-fts does not sweep.
  S8  verify_roundtrip() and dump_stripped() called directly: no sweep.

The closing condition on #5105: S1 plants a stale and a fresh dir with the CLI prefix, runs `verify`, shows only
the stale one gone, and goes red when the sweep call is removed.

Every cell sets TMPDIR (and tempfile.tempdir) to a per-test directory, so no cell touches the real temp dir. The
uid check (H4) is pinned only through the `uid=` parameter: ownership cannot be faked without root.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from _fake_owner import SnapshotOwner

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engram_backup  # noqa: E402
import engram_core  # noqa: E402

ENGRAM_BACKUP = REPO_ROOT / "src" / "engram" / "engram_backup.py"
FLAG_KEY = "engram_backup_cli_reads_via_owner"
PREFIX = ".engram-cli-owner-"
BOUND = 6 * 3600
HOUR = 3600

needs_non_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="chmod does not stop root"
)


@pytest.fixture(autouse=True)
def _restore_imports():
    mods, path = dict(sys.modules), list(sys.path)
    yield
    for name in [n for n in sys.modules if n not in mods]:
        del sys.modules[name]
    for name, mod in mods.items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod
    sys.path[:] = path


def _rm(p: Path) -> None:
    for f in p.rglob("*"):
        with contextlib.suppress(OSError):
            f.chmod(0o700 if f.is_dir() and not f.is_symlink() else 0o600)
    with contextlib.suppress(OSError):
        p.chmod(0o700)
    shutil.rmtree(p, ignore_errors=True)


@pytest.fixture
def home(monkeypatch):
    """A temp ENGRAM_HOME (short, under /tmp: an AF_UNIX path is <= 104 bytes) and a temp HOME."""
    d = Path(tempfile.mkdtemp(prefix="sw5105-", dir="/tmp"))
    fake_home = Path(tempfile.mkdtemp(prefix="sw5105-home-", dir="/tmp"))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("ENGRAM_HOME", str(d))
    monkeypatch.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    try:
        yield d
    finally:
        _rm(d)
        _rm(fake_home)


@pytest.fixture
def mk_tmp(monkeypatch):
    """Make a scratch 'system temp dir' and a function that points TMPDIR and tempfile.tempdir at one of them."""
    made = []

    def make() -> Path:
        d = Path(tempfile.mkdtemp(prefix="sw5105-tmp-", dir="/tmp"))
        made.append(d)
        return d

    def use(d: Path) -> str:
        monkeypatch.setenv("TMPDIR", str(d))
        monkeypatch.setattr(tempfile, "tempdir", str(d))
        return str(d)

    yield make, use
    for d in made:
        _rm(d)


def make_store(path: Path, nodes: int = 12) -> Path:
    old = os.environ.get("ENGRAM_HOME")
    os.environ["ENGRAM_HOME"] = str(path.parent)
    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        engram_core._run_db_one_time_setup(conn)
        conn.row_factory = None
        for i in range(nodes):
            conn.execute(
                "INSERT INTO nodes (id, type, claim, quoted_text, created_at) VALUES (?, 'observation', ?, ?, ?)",
                (f"ob_{i:04d}", f"claim {i} migration", f"quote {i}" if i % 3 == 0 else None,
                 f"2026-01-01T00:00:{i:02d}"))
        for i in range(1, nodes):
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'supports', ?)",
                (f"ob_{i:04d}", f"ob_{i - 1:04d}", "2026-01-02T00:00:00"))
        conn.commit()
        conn.close()
    finally:
        if old is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = old
    return path


@pytest.fixture
def live(home):
    return make_store(home / "knowledge.db")


def set_flag(home: Path, value=True) -> None:
    (home / "config.json").write_text(json.dumps({"engramd": {FLAG_KEY: value}}), encoding="utf-8")


def plant(parent: Path, name: str, seconds_old: float) -> Path:
    """A real dir holding one file (a stand-in store copy), its mtime `seconds_old` in the past."""
    d = parent / name
    d.mkdir(parents=True)
    (d / "knowledge.snap.db").write_bytes(b"orphan store copy")
    t = time.time() - seconds_old
    os.utime(d, (t, t))
    return d


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = engram_backup._main(argv)
    return rc, out.getvalue(), err.getvalue()


class Verb:
    def __init__(self, name: str, home: Path):
        self.name = name
        self.out = home / "out.sql"

    def argv(self, src) -> list:
        return ["verify", str(src)] if self.name == "verify" else ["dump", str(src), str(self.out)]


@pytest.fixture(params=["verify", "dump"])
def verb(request, home):
    return Verb(request.param, home)


def removed_line(path: Path, hours: int) -> str:
    return f"removed stale CLI owner temp dir: {path} (age {hours}h)"


# =====================================================================================================
# The helper: H1-H9
# =====================================================================================================

@pytest.fixture
def helper():
    from tools import _owner_read

    return _owner_read


@pytest.fixture
def sweep(helper):
    # looked up at CALL time, so a missing helper is a red test and not a fixture error
    return lambda *a, **k: helper.sweep_stale_tmpdirs(*a, **k)


def paths_of(pairs) -> list:
    return sorted(str(p) for p, _age in pairs)


def test_h0_the_result_is_a_named_tuple_removed_would_remove_error(helper, sweep, tmp_path):
    assert helper.SweepResult._fields == ("removed", "would_remove", "error")
    removed, would_remove, error = sweep(str(tmp_path), PREFIX, BOUND)
    assert (removed, would_remove, error) == ([], [], None)
    assert "sweep_stale_tmpdirs" in helper.__all__ and "SweepResult" in helper.__all__


@pytest.mark.parametrize("kind", ["absent", "file", "dangling_link"])
def test_h1_a_parent_that_is_not_a_directory_is_an_empty_result(sweep, tmp_path, kind):
    p = tmp_path / "parent"
    if kind == "file":
        p.write_text("x")
    elif kind == "dangling_link":
        p.symlink_to(tmp_path / "nowhere")
    res = sweep(str(p), PREFIX, BOUND)
    assert res.removed == [] and res.would_remove == [] and res.error is None, res


def test_h2_the_match_is_a_plain_string_prefix_not_a_glob_not_a_regex_not_a_substring(sweep, tmp_path):
    names = [".engram-cli-owner", "x.engram-cli-owner-y", "engram-cli-owner-a", ".engram-bk-owner-old",
             ".Engram-cli-owner-a"]
    planted = [plant(tmp_path, n, 7 * HOUR) for n in names]
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.removed == [] and res.error is None, res
    assert all(p.is_dir() and (p / "knowledge.snap.db").exists() for p in planted)
    # control in the same cell: a name that DOES start with the prefix is swept
    ok = plant(tmp_path, PREFIX + "real", 7 * HOUR)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert paths_of(res.removed) == [str(ok)] and not ok.exists(), res
    assert all(p.is_dir() for p in planted)


def test_h2_a_glob_or_regex_in_the_prefix_is_a_literal_string(sweep, tmp_path):
    d = plant(tmp_path, PREFIX + "a", 7 * HOUR)
    for odd in (".engram-*-owner-", ".engram.cli-owner-", ".engram-cli-owner-*", "^.engram-cli-owner-"):
        res = sweep(str(tmp_path), odd, BOUND)
        assert res.removed == [] and res.error is None and d.is_dir(), (odd, res)


def test_h3_a_regular_file_with_the_prefix_is_untouched(sweep, tmp_path):
    f = tmp_path / (PREFIX + "file")
    f.write_text("x")
    t = time.time() - 7 * HOUR
    os.utime(f, (t, t))
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.removed == [] and res.error is None and f.read_text() == "x", res


@pytest.mark.parametrize("target_kind", ["old_dir", "old_file", "dangling"])
def test_h3_a_symlink_with_the_prefix_is_never_followed_or_removed(sweep, tmp_path, target_kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    if target_kind == "old_dir":
        target = plant(outside, "old-dir", 7 * HOUR)
    elif target_kind == "old_file":
        target = outside / "old-file"
        target.write_text("x")
        t = time.time() - 7 * HOUR
        os.utime(target, (t, t))
    else:
        target = outside / "nowhere"
    parent = tmp_path / "parent"
    parent.mkdir()
    link = parent / (PREFIX + "link")
    link.symlink_to(target)
    # the link's own mtime is old too, so only the type check can save it
    t = time.time() - 7 * HOUR
    os.utime(link, (t, t), follow_symlinks=False)
    res = sweep(str(parent), PREFIX, BOUND)
    assert res.removed == [] and res.would_remove == [] and res.error is None, res
    assert link.is_symlink()
    if target_kind == "old_dir":
        assert target.is_dir() and (target / "knowledge.snap.db").read_bytes() == b"orphan store copy"
    elif target_kind == "old_file":
        assert target.read_text() == "x"


def test_h4_a_dir_owned_by_another_uid_is_untouched_and_the_default_uid_is_this_process(sweep, tmp_path):
    d = plant(tmp_path, PREFIX + "x", 7 * HOUR)
    res = sweep(str(tmp_path), PREFIX, BOUND, uid=os.getuid() + 1)
    assert res.removed == [] and res.error is None and d.is_dir(), res
    # control: the same dir, the default uid (this process's), is swept
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert paths_of(res.removed) == [str(d)] and not d.exists(), res
    d2 = plant(tmp_path, PREFIX + "y", 7 * HOUR)
    res = sweep(str(tmp_path), PREFIX, BOUND, uid=os.getuid())
    assert paths_of(res.removed) == [str(d2)] and not d2.exists(), res


def test_h5_the_age_bound_is_strict_and_the_removed_entry_carries_its_age(sweep, tmp_path):
    t0 = 1_700_000_000
    d = tmp_path / (PREFIX + "edge")
    d.mkdir()
    (d / "f").write_text("x")
    os.utime(d, (t0, t0))
    # exactly at the bound: NOT swept
    res = sweep(str(tmp_path), PREFIX, BOUND, now=t0 + BOUND)
    assert res.removed == [] and res.would_remove == [] and res.error is None and d.is_dir(), res
    # one second past: swept, with its age
    res = sweep(str(tmp_path), PREFIX, BOUND, now=t0 + BOUND + 1)
    assert [(str(p), a) for p, a in res.removed] == [(str(d), BOUND + 1)], res
    assert res.would_remove == [] and res.error is None and not d.exists()


def test_h5_age_is_now_minus_mtime_and_now_defaults_to_the_wall_clock(sweep, tmp_path):
    d = plant(tmp_path, PREFIX + "a", 10 * HOUR)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert len(res.removed) == 1 and abs(res.removed[0][1] - 10 * HOUR) < 120, res
    assert not d.exists()


def test_h6_a_fresh_dir_a_live_runs_is_untouched(sweep, tmp_path):
    d = plant(tmp_path, PREFIX + "live", 60)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.removed == [] and res.would_remove == [] and res.error is None, res
    assert (d / "knowledge.snap.db").read_bytes() == b"orphan store copy"


def test_h7_a_dry_run_removes_nothing_and_lists_the_dir(sweep, tmp_path):
    d = plant(tmp_path, PREFIX + "x", 7 * HOUR)
    res = sweep(str(tmp_path), PREFIX, BOUND, dry_run=True)
    assert res.removed == [] and res.error is None, res
    assert [str(p) for p, _a in res.would_remove] == [str(d)] and abs(res.would_remove[0][1] - 7 * HOUR) < 120
    assert (d / "knowledge.snap.db").exists()


@needs_non_root
def test_h8_scandir_denied_is_an_error_string_not_a_raise(sweep, tmp_path):
    parent = tmp_path / "parent"
    plant(parent, PREFIX + "x", 7 * HOUR)
    parent.chmod(0)
    try:
        with pytest.raises(PermissionError):  # control: chmod 0 really blocks the listing
            os.listdir(parent)
        res = sweep(str(parent), PREFIX, BOUND)
    finally:
        parent.chmod(0o700)
    assert res.removed == [] and res.would_remove == [], res
    assert res.error is not None and res.error.startswith("PermissionError: "), res
    assert (parent / (PREFIX + "x")).is_dir()


def test_h8_an_lstat_failure_is_an_error_string_not_a_raise(sweep, tmp_path, monkeypatch):
    d = plant(tmp_path, PREFIX + "x", 7 * HOUR)
    real = os.lstat

    def lstat(p, *a, **k):
        if os.path.basename(str(p)) == PREFIX + "x":
            raise OSError("planted lstat failure")
        return real(p, *a, **k)

    monkeypatch.setattr(os, "lstat", lstat)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.removed == [] and res.error == "OSError: planted lstat failure", res
    assert d.is_dir()


def test_h8_an_rmtree_failure_stops_at_the_first_failure_and_reports_what_went_before(sweep, tmp_path, monkeypatch):
    dirs = [plant(tmp_path, PREFIX + n, 7 * HOUR) for n in ("a", "b", "c")]
    failing = dirs[1]
    real = shutil.rmtree
    attempts = []

    def rmtree(path, *a, **k):
        attempts.append(os.path.abspath(str(path)))
        if os.path.abspath(str(path)) == str(failing):
            raise PermissionError("planted rmtree failure")
        return real(path, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.error == "PermissionError: planted rmtree failure", res
    assert failing.is_dir()
    gone = sorted(str(d) for d in dirs if not d.exists())
    assert paths_of(res.removed) == gone, (res, gone)  # what it reports removed is exactly what is gone
    assert attempts[-1] == str(failing), attempts  # stopped AT the first failure: nothing was attempted after it
    assert len(attempts) == len(gone) + 1


def test_h8_a_keyboard_interrupt_is_never_swallowed(sweep, tmp_path, monkeypatch):
    plant(tmp_path, PREFIX + "x", 7 * HOUR)

    def rmtree(path, *a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    with pytest.raises(KeyboardInterrupt):
        sweep(str(tmp_path), PREFIX, BOUND)


def test_h9_nothing_outside_parent_and_no_recursion_into_unswept_entries(sweep, tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    deeper = plant(parent / "sub", PREFIX + "x", 7 * HOUR)          # one level DEEPER
    sibling = plant(tmp_path, PREFIX + "sibling", 7 * HOUR)          # beside parent, not in it
    inside_file_dir = parent / "not-prefixed"
    nested = plant(inside_file_dir, PREFIX + "nested", 7 * HOUR)
    res = sweep(str(parent), PREFIX, BOUND)
    assert res.removed == [] and res.would_remove == [] and res.error is None, res
    assert all((d / "knowledge.snap.db").exists() for d in (deeper, sibling, nested))


# =====================================================================================================
# U15 (backup_knowledge_db) keeps its exact output (its behaviour cells are test_backup_owner_snapshot_3872.py C9,
# unedited). Those cells check the lines only by substring, so this one pins the lines whole.
# =====================================================================================================

def load_u15(monkeypatch):
    import importlib.util

    sys.path.append(_SRC_ENGRAM)
    spec = importlib.util.spec_from_file_location("backup_knowledge_db_5105",
                                                  str(REPO_ROOT / "src" / "engram" / "tools" / "backup_knowledge_db.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_u15_the_wrapper_prints_exactly_the_lines_it_always_printed(tmp_path, monkeypatch, capsys):
    mod = load_u15(monkeypatch)
    p = ".engram-bk-owner-"
    stale = plant(tmp_path, p + "stale", 7 * HOUR)
    mod._sweep_stale_owner_tmpdirs(str(tmp_path), False)
    cap = capsys.readouterr()
    assert cap.out == f"removed stale owner temp dir: {stale} (age 7h)\n" and cap.err == "", cap
    assert not stale.exists()
    dry = plant(tmp_path, p + "dry", 7 * HOUR)
    mod._sweep_stale_owner_tmpdirs(str(tmp_path), True)
    cap = capsys.readouterr()
    assert cap.out == f"[dry-run] would remove stale owner temp dir: {dry}\n" and cap.err == "", cap
    assert dry.is_dir()
    real = shutil.rmtree

    def rmtree(path, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    mod._sweep_stale_owner_tmpdirs(str(tmp_path), False)
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == "warning: stale owner temp-dir sweep failed: PermissionError: denied\n", cap
    monkeypatch.setattr(shutil, "rmtree", real)


# =====================================================================================================
# The CLI: S1-S8
# =====================================================================================================

def baseline(verb, mk_tmp, argv_src, owner_home=None):
    """The same run in an EMPTY temp dir: what the command prints and returns with nothing to sweep."""
    make, use = mk_tmp
    d = make()
    use(d)
    if owner_home is not None:
        with SnapshotOwner(owner_home):
            return run_cli(verb.argv(argv_src))
    return run_cli(verb.argv(argv_src))


def test_s1_flag_on_the_stale_dir_goes_the_fresh_one_stays_and_the_result_is_unchanged(home, live, mk_tmp, verb):
    """The closing condition on #5105."""
    make, use = mk_tmp
    set_flag(home)
    want = baseline(verb, mk_tmp, live, owner_home=home)
    assert want[0] == 0 and want[2] == "", want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    fresh = plant(tmp, PREFIX + "fresh", 60)
    with SnapshotOwner(home):
        rc, so, se = run_cli(verb.argv(live))
    assert (rc, so) == (want[0], want[1]), (rc, so, se)
    assert se == removed_line(stale, 7) + "\n", se
    assert not stale.exists()
    assert (fresh / "knowledge.snap.db").read_bytes() == b"orphan store copy"
    assert "removed stale" not in so


@pytest.mark.parametrize("mode", ["flag_absent", "flag_false", "flag_on_other_file", "config_malformed"])
def test_s2_the_stale_dir_is_swept_on_every_flag_off_path_too(home, live, mk_tmp, verb, mode, tmp_path):
    make, use = mk_tmp
    src = live
    if mode == "flag_false":
        set_flag(home, False)
    elif mode == "flag_on_other_file":
        set_flag(home)
        src = Path(shutil.copy(live, tmp_path / "copy.db"))
    elif mode == "config_malformed":
        (home / "config.json").write_text("{not json", encoding="utf-8")
    want = baseline(verb, mk_tmp, src)
    assert want[0] == 0, want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    fresh = plant(tmp, PREFIX + "fresh", 60)
    rc, so, se = run_cli(verb.argv(src))
    assert (rc, so) == (want[0], want[1]), (rc, so, se)
    assert se == want[2] + removed_line(stale, 7) + "\n", (se, want[2])
    assert not stale.exists() and fresh.is_dir()


def test_s2_the_real_script_entry_point_sweeps_the_tmpdir_it_is_given(home, live, mk_tmp, verb, tmp_path):
    make, _use = mk_tmp
    tmp = make()
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    fresh = plant(tmp, PREFIX + "fresh", 60)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR")}
    env["TMPDIR"] = str(tmp)
    r = subprocess.run([sys.executable, str(ENGRAM_BACKUP), *verb.argv(live)],
                       capture_output=True, text=True, env=env, cwd=str(home), timeout=120)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert r.stderr.splitlines() == [removed_line(stale, 7)], r.stderr
    assert not stale.exists() and fresh.is_dir()
    assert "removed stale" not in r.stdout


def test_s3_owner_down_the_stale_dir_is_already_gone_and_the_refusal_is_unchanged(home, live, mk_tmp, verb):
    make, use = mk_tmp
    set_flag(home)
    want = baseline(verb, mk_tmp, live)  # no owner listening: DOWN
    assert want[0] == 1 and want[1] == "" and want[2].startswith("error:") and want[2].count("\n") == 1, want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    fresh = plant(tmp, PREFIX + "fresh", 60)
    rc, so, se = run_cli(verb.argv(live))
    assert (rc, so) == (1, ""), (rc, so, se)
    assert not stale.exists(), "the sweep must precede owner contact"
    assert fresh.is_dir()
    assert se.splitlines() == [removed_line(stale, 7)] + want[2].splitlines(), (se, want[2])


@pytest.mark.parametrize("mode", ["on", "off"])
def test_s4_prefix_exact_real_dirs_only_age_bound_through_the_cli(home, live, mk_tmp, verb, mode):
    make, use = mk_tmp
    if mode == "on":
        set_flag(home)
    tmp = make()
    use(tmp)
    old = 7 * HOUR
    keep_dirs = [plant(tmp, n, old) for n in (".engram-bk-owner-old", ".engram-cli-owner", "x.engram-cli-owner-y")]
    keep_dirs.append(plant(tmp, PREFIX + "fresh", 60))
    f = tmp / (PREFIX + "file")
    f.write_text("x")
    t = time.time() - old
    os.utime(f, (t, t))
    outside = plant(home / "elsewhere", "old-dir", old)
    link = tmp / (PREFIX + "link")
    link.symlink_to(outside)
    os.utime(link, (t, t), follow_symlinks=False)
    if mode == "on":
        with SnapshotOwner(home):
            rc, so, se = run_cli(verb.argv(live))
    else:
        rc, so, se = run_cli(verb.argv(live))
    assert rc == 0, (so, se)
    assert all(d.is_dir() and (d / "knowledge.snap.db").exists() for d in keep_dirs)
    assert f.read_text() == "x" and link.is_symlink()
    assert outside.is_dir() and (outside / "knowledge.snap.db").exists()
    assert "removed stale" not in se and "sweep failed" not in se, se


# S5 and `verify`: verify_roundtrip() itself writes its scratch files into the system temp dir
# (tempfile.mktemp), so with TMPDIR chmod 000 / 555 the verb fails on its OWN work whatever the sweep does, and
# "identical to the no-sweep run" is not a comparison that exists. The chmod cells therefore run for `dump` (its
# temp file goes beside `out_sql`, not into TMPDIR); `verify` gets the same two failures injected at the call
# (os.scandir denied on TMPDIR; shutil.rmtree denied on the stale dir), in the style of U15's C9e.

def check_warned_not_failed(want, got, stale):
    rc, so, se = got
    assert (rc, so) == (want[0], want[1]), (rc, so, se)
    lines = se.splitlines()
    assert len(lines) == 1 and lines[0].startswith("warning: stale CLI owner temp-dir sweep failed: "), se
    assert "PermissionError" in lines[0], se
    assert stale.exists()


@needs_non_root
def test_s5a_an_unreadable_tmpdir_never_fails_dump(home, live, mk_tmp):
    make, use = mk_tmp
    dump = Verb("dump", home)
    want = baseline(dump, mk_tmp, live)
    assert want[0] == 0 and want[2] == "", want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    tmp.chmod(0)
    try:
        with pytest.raises(PermissionError):  # control: chmod 000 really blocks the listing
            os.listdir(tmp)
        got = run_cli(dump.argv(live))
    finally:
        tmp.chmod(0o700)
    check_warned_not_failed(want, got, stale)


@needs_non_root
def test_s5b_a_stale_dir_that_cannot_be_removed_never_fails_dump(home, live, mk_tmp):
    make, use = mk_tmp
    dump = Verb("dump", home)
    want = baseline(dump, mk_tmp, live)  # flag absent: the run itself needs no temp file in TMPDIR
    assert want[0] == 0 and want[2] == "", want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    tmp.chmod(0o555)
    try:
        with pytest.raises(PermissionError):  # control: chmod 555 really blocks changing the directory
            (tmp / "probe").write_text("x")
        got = run_cli(dump.argv(live))
    finally:
        tmp.chmod(0o700)
    check_warned_not_failed(want, got, stale)


@pytest.mark.parametrize("injected", ["scandir_denied", "rmtree_denied"])
def test_s5_injected_a_failing_sweep_never_fails_either_verb(home, live, mk_tmp, verb, monkeypatch, injected):
    make, use = mk_tmp
    want = baseline(verb, mk_tmp, live)
    assert want[0] == 0 and want[2] == "", want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    if injected == "scandir_denied":
        real = os.scandir

        def scandir(path=".", *a, **k):
            if os.path.abspath(str(path)) == str(tmp):
                raise PermissionError("planted scandir denial")
            return real(path, *a, **k)

        monkeypatch.setattr(os, "scandir", scandir)
    else:
        real = shutil.rmtree

        def rmtree(path, *a, **k):
            if os.path.abspath(str(path)) == str(stale):
                raise PermissionError("planted rmtree denial")
            return real(path, *a, **k)

        monkeypatch.setattr(shutil, "rmtree", rmtree)
    got = run_cli(verb.argv(live))
    check_warned_not_failed(want, got, stale)


def run_with_order_spies(home, monkeypatch, argv, owner):
    from tools import _owner_read

    events, calls = [], []
    real_sweep, real_mkdtemp = _owner_read.sweep_stale_tmpdirs, tempfile.mkdtemp
    sig = inspect.signature(real_sweep)

    def sweep_spy(*a, **k):
        events.append("sweep")
        calls.append(dict(sig.bind(*a, **k).arguments))
        return real_sweep(*a, **k)

    def mkdtemp_spy(*a, **k):
        events.append("mkdtemp")
        return real_mkdtemp(*a, **k)

    monkeypatch.setattr(_owner_read, "sweep_stale_tmpdirs", sweep_spy)
    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp_spy)
    if owner:
        with SnapshotOwner(home):
            res = run_cli(argv)
    else:
        res = run_cli(argv)
    return events, calls, res


@pytest.mark.parametrize("path", ["on_ok", "on_owner_down", "off_absent", "on_other_file"])
def test_s6_the_sweep_is_strictly_before_this_runs_own_mkdtemp(home, live, mk_tmp, verb, monkeypatch, tmp_path, path):
    make, use = mk_tmp
    tmp = use(make())
    src = live
    if path.startswith("on"):
        set_flag(home)
    if path == "on_other_file":
        src = Path(shutil.copy(live, tmp_path / "copy.db"))
    events, calls, (rc, so, se) = run_with_order_spies(home, monkeypatch, verb.argv(src), owner=(path == "on_ok"))
    assert rc == (1 if path == "on_owner_down" else 0), (rc, so, se)
    expected = ["sweep", "mkdtemp"] if path in ("on_ok", "on_owner_down") else ["sweep"]
    assert events == expected, events
    assert len(calls) == 1
    assert (calls[0]["parent"], calls[0]["prefix"], calls[0]["max_age_seconds"]) == (tmp, PREFIX, BOUND), calls


def test_s7_rebuild_fts_does_not_sweep(home, live, mk_tmp, tmp_path):
    make, use = mk_tmp
    tmp = use(make())
    stale = plant(Path(tmp), PREFIX + "stale", 7 * HOUR)
    copy = Path(shutil.copy(live, tmp_path / "copy.db"))
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert (rc, so, se) == (0, "FTS rebuilt\n", ""), (rc, so, se)
    assert stale.is_dir()
    rc, so, se = run_cli(["rebuild-fts", str(live)])  # the refusal path makes no temp dir either
    assert rc == 2 and "removed stale" not in se, (rc, se)
    assert stale.is_dir()


def test_s8_the_direct_functions_do_not_sweep(home, live, mk_tmp):
    make, use = mk_tmp
    tmp = use(make())
    stale = plant(Path(tmp), PREFIX + "stale", 7 * HOUR)
    rep = engram_backup.verify_roundtrip(str(live))
    assert rep["nodes"] == 12
    stats = engram_backup.dump_stripped(str(live), str(home / "direct.sql"))
    assert stats["statements"] > 0
    assert stale.is_dir() and (stale / "knowledge.snap.db").exists()


# =====================================================================================================
# Round 2 (reviewer-fairy round 1 and a reproduced defect)
# =====================================================================================================

# ---- a helper module that cannot be loaded never fails the command (the sweep adds no line of its own) ----

def _planted_load_failure(exc_cls):
    def broken():
        raise exc_cls("module top-level failed")

    return broken


@pytest.mark.parametrize("exc_cls", [RuntimeError, SyntaxError])
def test_s9_a_helper_module_that_fails_to_load_never_fails_the_command(home, live, mk_tmp, verb, monkeypatch, exc_cls):
    """The flag gate around the same load catches Exception and prints ONE line; the sweep must neither raise nor
    add a line (control: with `except ImportError` only, the sweep raises out of verify/dump)."""
    make, use = mk_tmp
    use(make())
    want = baseline(verb, mk_tmp, live)
    assert want[0] == 0 and want[2] == "", want
    tmp = make()
    use(tmp)
    stale = plant(tmp, PREFIX + "stale", 7 * HOUR)
    monkeypatch.setattr(engram_backup, "_cli_owner_read_module", _planted_load_failure(exc_cls))
    rc, so, se = run_cli(verb.argv(live))
    assert (rc, so) == (want[0], want[1]), (rc, so, se)
    assert se == f"engramd.{FLAG_KEY}: engramd_owner_flags failed: {exc_cls.__name__}\n", se  # the gate's one line
    assert "Traceback" not in se and "sweep failed" not in se
    assert stale.is_dir()  # nothing could be swept without the helper


# ---- U15's wrapper passes `now=` through to the helper ----------------------------------------------------

def test_u15_the_wrapper_uses_the_now_it_is_given_not_the_wall_clock(tmp_path, monkeypatch, capsys):
    mod = load_u15(monkeypatch)
    t0 = 1_700_000_000
    now = t0 + 10 * HOUR
    old = tmp_path / ".engram-bk-owner-old"
    mid = tmp_path / ".engram-bk-owner-mid"
    for d, m in ((old, t0), (mid, now - HOUR)):
        d.mkdir()
        (d / "f").write_text("x")
        os.utime(d, (m, m))
    # at the wall clock BOTH are years old and would be swept; at the given now only `old` is past the 6 h bound
    mod._sweep_stale_owner_tmpdirs(str(tmp_path), False, now=now)
    cap = capsys.readouterr()
    assert cap.out == f"removed stale owner temp dir: {old} (age 10h)\n" and cap.err == "", cap
    assert not old.exists() and mid.is_dir()


# ---- H10: an entry that vanishes is skipped and the sweep continues -------------------------------------------

def test_h10a_an_entry_gone_before_lstat_is_skipped_and_the_next_stale_one_is_still_removed(sweep, tmp_path, monkeypatch):
    a = plant(tmp_path, PREFIX + "a", 7 * HOUR)
    b = plant(tmp_path, PREFIX + "b", 7 * HOUR)
    real = os.lstat

    def lstat(p, *args, **kw):
        if os.path.basename(str(p)) == PREFIX + "a":
            raise FileNotFoundError(2, "vanished", str(p))
        return real(p, *args, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.error is None, res
    assert paths_of(res.removed) == [str(b)] and not b.exists(), res
    assert a.is_dir()  # skipped, not removed


def test_h10b_an_entry_gone_during_rmtree_is_skipped_and_the_next_stale_one_is_still_removed(sweep, tmp_path, monkeypatch):
    a = plant(tmp_path, PREFIX + "a", 7 * HOUR)
    b = plant(tmp_path, PREFIX + "b", 7 * HOUR)
    real = shutil.rmtree

    def rmtree(path, *args, **kw):
        if os.path.basename(str(path)) == PREFIX + "a":
            raise FileNotFoundError(2, "vanished", str(path))
        return real(path, *args, **kw)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.error is None, res
    assert paths_of(res.removed) == [str(b)] and not b.exists(), res
    assert a.is_dir()  # the raise happened before anything was removed: not reported as removed


@pytest.mark.parametrize("where", ["lstat", "rmtree"])
def test_h10c_control_any_other_error_on_one_entry_still_stops_the_sweep_with_error_set(sweep, tmp_path, monkeypatch, where):
    plant(tmp_path, PREFIX + "a", 7 * HOUR)
    plant(tmp_path, PREFIX + "b", 7 * HOUR)
    real_lstat, real_rmtree = os.lstat, shutil.rmtree
    attempts = []

    def lstat(p, *args, **kw):
        if where == "lstat" and os.path.basename(str(p)) == PREFIX + "a":
            attempts.append(str(p))
            raise PermissionError(13, "planted", str(p))
        return real_lstat(p, *args, **kw)

    def rmtree(path, *args, **kw):
        if where == "rmtree" and os.path.basename(str(path)) == PREFIX + "a":
            attempts.append(str(path))
            raise PermissionError(13, "planted", str(path))
        return real_rmtree(path, *args, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    res = sweep(str(tmp_path), PREFIX, BOUND)
    assert res.error is not None and res.error.startswith("PermissionError: "), res
    assert len(attempts) == 1
