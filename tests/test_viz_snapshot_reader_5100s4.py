"""engram#5100 slice 4: the viz snapshot reader (`viz.data.snapshot_reader`), contract cells.

Written BEFORE the reader (contract-first). The contract is the slice 4 contract and its two
amendments (issue comments 7603357110, 7603385907, 7629568944) and the security read of the
second (7629607250). The reader, as these cells name it:

    Refused(reason, detail)             a named refusal; `reason` is one short token
    NotPublished                        no own file at all (not a refusal: the seat has none)
    accepted_versions()                 {"narrow": {...}, "full": {...}, "own": {...}}, computed
                                        at call time from the publisher's constants
    check_root(root, uid=None)          root and the chain above it
    list_seats(root, uid=None)          -> [SeatEntry(name, path, refusal)], root checked first
    open_shared(root, name, uid=None, now=None) -> Snapshot   (or raises Refused)
    open_own(home, uid=None, now=None)          -> Snapshot   (or raises NotPublished / Refused)

The cells that need a file owned by someone else spoof the owner uid (`_spoof_uid`): a test cannot
chown to another account. Every other cell uses a real file the real writer produced.

R1 root and the chain above it; R2 name and seat directory; R3 latest.db; R4 sidecars;
R5 the open (connect_ro, immutable, no sidecar created); R6 the view and version check, and its
order; R7 every SQLite error named; R8 freshness; R9 the own view's isolation; R10 the accepted
set derives from the publisher's constants; R11 the descriptor checks.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_views as views  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

UID = os.geteuid()


@pytest.fixture
def sr():
    from viz.data import snapshot_reader
    return snapshot_reader


def _refusal(sr, fn, *a, **kw):
    with pytest.raises(sr.Refused) as ei:
        fn(*a, **kw)
    return ei.value


def _spoof_uid(monkeypatch, mapping):
    """Make os.lstat/os.stat/os.fstat report another owner for the given paths."""
    real = {os.path.realpath(p): uid for p, uid in mapping.items()}
    by_ino = {}
    for p, uid in mapping.items():
        st = os.lstat(p)
        by_ino[(st.st_dev, st.st_ino)] = uid
    orig = {n: getattr(os, n) for n in ("lstat", "stat", "fstat")}

    def wrap(name):
        def inner(*a, **kw):
            st = orig[name](*a, **kw)
            uid = by_ino.get((st.st_dev, st.st_ino))
            if uid is None:
                return st
            lst = list(st)
            lst[4] = uid
            return os.stat_result(lst)
        return inner

    for n in orig:
        monkeypatch.setattr(os, n, wrap(n))
    return real


@pytest.fixture
def world(tmp_path):
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "sol", view="narrow", own=True)
    return tmp_path, root, seat


# --- R1: the root, and the chain above it ----------------------------------------------------


def test_r1_a_good_root_passes(sr, world):
    _, root, _ = world
    sr.check_root(root)


@pytest.mark.parametrize("bits", [0o775, 0o757, 0o777, 0o722])
def test_r1_a_root_a_group_or_other_account_can_write_is_refused(sr, tmp_path, bits):
    root = fx.make_root(tmp_path, mode=0o755)
    os.chmod(root, bits)
    r = _refusal(sr, sr.check_root, root)
    assert r.reason == "root_writable" and root in r.detail


def test_r1_a_symlinked_root_is_refused(sr, tmp_path):
    real = fx.make_root(tmp_path, "real")
    link = tmp_path / "link"
    link.symlink_to(real)
    assert _refusal(sr, sr.check_root, str(link)).reason == "root_symlink"


def test_r1_a_missing_root_and_a_file_root_have_their_own_reasons(sr, tmp_path):
    assert _refusal(sr, sr.check_root, str(tmp_path / "nope")).reason == "root_missing"
    f = tmp_path / "f"
    f.write_text("x")
    assert _refusal(sr, sr.check_root, str(f)).reason == "root_not_directory"


def test_r1_a_root_owned_by_a_seat_uid_is_refused_a_root_owned_by_viz_uid_passes(
        sr, tmp_path):
    root = fx.make_root(tmp_path)
    sr.check_root(root, uid=UID)  # owned by the uid viz runs as: accepted
    r = _refusal(sr, sr.check_root, root, uid=UID + 1)  # owned by someone else, not root
    assert r.reason == "root_owner" and str(UID) in r.detail


@pytest.mark.skipif(sys.platform == "darwin" or not os.path.isdir("/usr"),
                    reason="needs a root-owned directory chain")
def test_r1_a_root_owned_by_root_passes_whoever_viz_runs_as(sr):
    if os.lstat("/usr").st_uid != 0 or os.lstat("/usr").st_mode & 0o022:
        pytest.skip("/usr is not a plain root-owned directory here")
    sr.check_root("/usr", uid=UID + 12345)


def test_r1_a_writable_ancestor_refuses_naming_the_component(sr, tmp_path):
    outer = tmp_path / "outer"
    outer.mkdir()
    mid = outer / "mid"
    mid.mkdir()
    root = fx.make_root(mid)
    os.chmod(outer, 0o775)  # the root and mid are fine; the account that can write outer can swap mid
    r = _refusal(sr, sr.check_root, root)
    assert r.reason == "ancestor_writable"
    assert str(outer) in r.detail and str(mid) not in r.detail.replace(str(outer), "")


def test_r1_the_chain_stops_at_the_first_ancestor_owned_by_another_uid(sr, tmp_path, monkeypatch):
    """/tmp (or whatever is above the test dir) is owned by someone else, and world-writable with
    the sticky bit: the walk stops there instead of refusing every install."""
    root = fx.make_root(tmp_path)
    sr.check_root(root)  # real /tmp ancestors are not walked past the first foreign owner
    parent = tmp_path
    os.chmod(parent, 0o777)  # still ours: walked, refused
    try:
        assert _refusal(sr, sr.check_root, root).reason == "ancestor_writable"
    finally:
        os.chmod(parent, 0o755)
    _spoof_uid(monkeypatch, {str(parent): UID + 1})  # now foreign: not walked above, so not refused
    os.chmod(parent, 0o1777)  # sticky, like /tmp: the boundary component itself is checked (F10)
    sr.check_root(root)


def test_r1_the_root_is_checked_at_every_discovery_not_once(sr, tmp_path):
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view="narrow")
    assert [e.name for e in sr.list_seats(root)] == ["sol"]
    # a root replaced after startup: renamed away, a looser directory put in its place
    os.rename(root, str(tmp_path / "old-root"))
    os.mkdir(root)
    os.chmod(root, 0o777)
    assert _refusal(sr, sr.list_seats, root).reason == "root_writable"


def test_r1_a_root_path_with_question_mark_and_hash_renders_and_creates_no_file(sr, tmp_path):
    root = fx.make_root(tmp_path, "r?x#y")
    seat = fx.seed_seat(tmp_path, root, "sol", view="narrow")

    def tree():
        return sorted(str(p) for p in Path(tmp_path).rglob("*"))

    before = tree()
    with sr.open_shared(root, "sol") as snap:
        assert snap.view == "narrow"
        snap.conn.execute("SELECT COUNT(*) FROM nodes").fetchall()
        during = tree()
    assert during == before  # no -wal, -shm, stray truncated-path file while open
    assert tree() == before  # and none after close
    assert not os.path.exists(str(tmp_path / "snaproot"))  # the truncated path (#3513)
    assert not os.path.exists(os.path.join(str(tmp_path), "r"))


# --- R2: the name and the seat directory -----------------------------------------------------


@pytest.mark.parametrize("name", ["Sol", "-sol", "_sol", "a" * 65, "so l", "sol.d", "SOL"])
def test_r2_a_bad_name_is_shown_unavailable_with_the_reason_name(sr, tmp_path, name):
    root = fx.make_root(tmp_path)
    os.mkdir(os.path.join(root, name))
    (entry,) = sr.list_seats(root)
    assert entry.name == name
    assert entry.refusal is not None and entry.refusal.reason == "name"
    assert _refusal(sr, sr.open_shared, root, name).reason == "name"


@pytest.mark.parametrize("name", ["sol", "a", "0abc", "a-b_c", "a" * 64])
def test_r2_a_good_name_passes_the_pattern(sr, tmp_path, name):
    root = fx.make_root(tmp_path)
    os.mkdir(os.path.join(root, name))
    (entry,) = sr.list_seats(root)
    assert entry.refusal is None


def test_r2_a_symlinked_seat_directory_is_refused_and_never_followed(sr, tmp_path):
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "real", view="narrow")
    os.symlink(os.path.join(root, "real"), os.path.join(root, "link"))
    by = {e.name: e for e in sr.list_seats(root)}
    assert by["real"].refusal is None
    assert by["link"].refusal.reason == "seat_dir_symlink"
    assert _refusal(sr, sr.open_shared, root, "link").reason == "seat_dir_symlink"


def test_r2_a_file_where_a_seat_directory_should_be_is_not_a_seat(sr, tmp_path):
    root = fx.make_root(tmp_path)
    Path(root, "afile").write_text("x")
    assert sr.list_seats(root) == []
    assert _refusal(sr, sr.open_shared, root, "afile").reason == "seat_dir_not_directory"


def test_r2_only_the_roots_immediate_subdirectories_are_listed(sr, tmp_path):
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view="narrow")
    os.makedirs(os.path.join(root, "sol", "deeper"))
    os.makedirs(os.path.join(root, "x", "y"))
    assert sorted(e.name for e in sr.list_seats(root)) == ["sol", "x"]


# --- R3: latest.db --------------------------------------------------------------------------


def test_r3_a_good_file_opens(sr, world):
    _, root, _ = world
    with sr.open_shared(root, "sol") as snap:
        assert snap.view == "narrow" and snap.kind == "shared"


def test_r3_a_missing_latest_db_is_its_own_reason(sr, tmp_path):
    root = fx.make_root(tmp_path)
    os.mkdir(os.path.join(root, "sol"))
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "latest_missing"


def test_r3_a_symlinked_latest_db_is_refused_and_its_target_never_opened(sr, world, monkeypatch):
    tmp, root, seat = world
    latest = os.path.join(root, "sol", "latest.db")
    os.rename(latest, str(tmp / "elsewhere.db"))
    os.symlink(str(tmp / "elsewhere.db"), latest)
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: opened.append(a) or real(*a, **k))
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "latest_symlink"
    assert opened == []


def test_r3_a_hard_linked_latest_db_is_refused(sr, world):
    tmp, root, _ = world
    os.link(os.path.join(root, "sol", "latest.db"), str(tmp / "second-name.db"))
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "latest_hardlinks"


def test_r3_a_directory_or_fifo_named_latest_db_is_not_a_regular_file(sr, tmp_path):
    root = fx.make_root(tmp_path)
    os.makedirs(os.path.join(root, "sol", "latest.db"))
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "latest_not_regular"


def test_r3_an_owner_that_differs_from_the_seat_directorys_is_refused(sr, world, monkeypatch):
    _, root, _ = world
    _spoof_uid(monkeypatch, {os.path.join(root, "sol", "latest.db"): UID + 7})
    r = _refusal(sr, sr.open_shared, root, "sol")
    assert r.reason == "latest_owner" and str(UID + 7) in r.detail


def test_r3_the_owner_check_compares_to_the_seat_directory_not_to_the_root_or_viz(
        sr, world, monkeypatch):
    """Mutant (b) guard: file and seat dir both owned by another uid (not the root's, not viz's)
    agree with each other and pass this check."""
    _, root, _ = world
    other = UID + 7
    _spoof_uid(monkeypatch, {os.path.join(root, "sol", "latest.db"): other,
                             os.path.join(root, "sol"): other})
    with sr.open_shared(root, "sol") as snap:
        assert snap.view == "narrow"


# --- R4: sidecars by prefix -----------------------------------------------------------------


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", ".anything", ".bak", "x", "-new"])
def test_r4_any_sibling_starting_with_latest_db_refuses(sr, world, suffix):
    _, root, _ = world
    Path(root, "sol", "latest.db" + suffix).write_text("x")
    r = _refusal(sr, sr.open_shared, root, "sol")
    assert r.reason == "sidecar" and ("latest.db" + suffix) in r.detail


def test_r4_an_unrelated_sibling_does_not_refuse_and_is_never_opened(sr, world, monkeypatch):
    _, root, _ = world
    Path(root, "sol", "notes.txt").write_text("x")
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: opened.append(a[0]) or real(*a, **k))
    with sr.open_shared(root, "sol"):
        pass
    assert len(opened) == 1 and "latest.db" in opened[0] and "notes" not in opened[0]


# --- R5: the open ---------------------------------------------------------------------------


def test_r5_the_open_goes_through_connect_ro_immutable_by_exact_path(sr, world, monkeypatch):
    _, root, _ = world
    calls = []
    real = sr.connect_ro

    def spy(path, **kw):
        calls.append((str(path), kw))
        return real(path, **kw)

    monkeypatch.setattr(sr, "connect_ro", spy)
    with sr.open_shared(root, "sol"):
        pass
    assert calls == [(os.path.join(root, "sol", "latest.db"), {"immutable": True})]


def test_r5_no_wal_or_shm_appears_open_or_closed(sr, world):
    _, root, _ = world
    d = os.path.join(root, "sol")
    before = sorted(os.listdir(d))
    with sr.open_shared(root, "sol") as snap:
        snap.conn.execute("SELECT COUNT(*) FROM nodes").fetchall()
        snap.conn.execute("SELECT COUNT(*) FROM edges").fetchall()
        assert sorted(os.listdir(d)) == before
    assert sorted(os.listdir(d)) == before


def test_r5_a_live_store_never_opens_even_renamed_into_place(sr, tmp_path, monkeypatch):
    """A live knowledge.db copied to latest.db has one link and a matching owner: only the view
    check refuses it (R6), and it must refuse before any other read."""
    root = fx.make_root(tmp_path)
    home, conn = fx.make_store(tmp_path, "live")
    conn.close()
    d = fx._mk_seat_dir(root, "sol")
    import shutil
    shutil.copyfile(str(home / "knowledge.db"), os.path.join(d, "latest.db"))
    os.chmod(os.path.join(d, "latest.db"), 0o640)
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "no_snapshot_meta"


# --- R6: the view and version check, and its order ----------------------------------------


def _set_meta(path, **cols):
    c = sqlite3.connect(path)
    for k, v in cols.items():
        c.execute(f"UPDATE snapshot_meta SET {k} = ?", (v,))
    c.commit()
    c.close()


@pytest.mark.parametrize("view", ["narrow", "full"])
def test_r6_each_shared_view_is_accepted_with_its_own_version(sr, tmp_path, view):
    import engram_snapshot_narrow as _nr
    import engram_snapshot_views as _views

    # The version the publisher writes today, read from its constant (never copied here).
    ver = {"narrow": _nr.SCHEMA_VERSION, "full": _views.FULL_SCHEMA_VERSION}[view]
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view=view)
    with sr.open_shared(root, "sol") as snap:
        assert (snap.view, snap.schema_version) == (view, ver)


@pytest.mark.parametrize("view", ["narrow", "full"])
def test_r6_each_shared_view_is_refused_with_any_other_version(sr, tmp_path, view):
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view=view)
    path = os.path.join(root, "sol", "latest.db")
    ok = sr.accepted_versions()[view]
    for bad in (max(ok) + 1, max(ok) + 7, 0, min(ok) - 1):
        _set_meta(path, schema_version=bad)
        r = _refusal(sr, sr.open_shared, root, "sol")
        assert r.reason == "schema_version" and str(bad) in r.detail, bad


def test_r6_an_unknown_view_is_refused_by_name(sr, world):
    _, root, _ = world
    _set_meta(os.path.join(root, "sol", "latest.db"), view="bogus")
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "view"


def test_r6_an_own_file_in_the_shared_root_is_refused_by_name_and_never_shown(sr, tmp_path):
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "sol", view=None, own=True)
    d = fx._mk_seat_dir(root, "sol")
    import shutil
    shutil.copyfile(seat.own, os.path.join(d, "latest.db"))
    os.chmod(os.path.join(d, "latest.db"), 0o640)
    r = _refusal(sr, sr.open_shared, root, "sol")
    assert r.reason == "own_view_in_shared_root"


def test_r6_the_own_file_takes_own_with_its_version_only_and_refuses_the_rest(sr, tmp_path):
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "sol", view="narrow", own=True)
    import engram_snapshot_views as _views

    own_ver = _views.OWN_SCHEMA_VERSION  # what the publisher writes today
    with sr.open_own(seat.home) as snap:
        assert (snap.view, snap.schema_version, snap.kind) == ("own", own_ver, "own")
    _set_meta(seat.own, schema_version=own_ver + 1)
    assert _refusal(sr, sr.open_own, seat.home).reason == "schema_version"
    _set_meta(seat.own, schema_version=own_ver, view="full")
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_wrong_view"
    _set_meta(seat.own, view="narrow")
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_wrong_view"


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r6_snapshot_meta_is_the_first_statement_after_connect(sr, world, monkeypatch, which):
    """[F] the order, not only the outcome: a wrong-view file often fails later anyway on its
    tables, so the cell spies on the first statement the connection executes."""
    _, root, seat = world
    seen = []
    real = sr.connect_ro

    def spy(path, **kw):
        conn = real(path, **kw)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(sr, "connect_ro", spy)
    if which == "shared":
        with sr.open_shared(root, "sol") as snap:
            snap.conn.execute("SELECT COUNT(*) FROM nodes").fetchall()
    else:
        with sr.open_own(seat.home) as snap:
            snap.conn.execute("SELECT COUNT(*) FROM nodes").fetchall()
    assert seen, "no statement traced"
    assert "snapshot_meta" in seen[0], seen[:3]


# --- R7: every SQLite error on this path is named -----------------------------------------


def test_r7_a_file_that_is_not_a_database(sr, tmp_path):
    root = fx.make_root(tmp_path)
    d = fx._mk_seat_dir(root, "sol")
    Path(d, "latest.db").write_bytes(b"this is not a database" * 50)
    os.chmod(os.path.join(d, "latest.db"), 0o640)
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "not_a_database"


def test_r7_a_database_without_snapshot_meta(sr, tmp_path):
    root = fx.make_root(tmp_path)
    d = fx._mk_seat_dir(root, "sol")
    c = sqlite3.connect(os.path.join(d, "latest.db"))
    c.execute("CREATE TABLE nodes (id TEXT)")
    c.commit()
    c.close()
    os.chmod(os.path.join(d, "latest.db"), 0o640)
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "no_snapshot_meta"


@pytest.mark.parametrize("message,reason", [
    ("database disk image is malformed", "corrupt"),
    ("database is locked", "locked"),
    ("unable to open database file", "sqlite_error"),
])
def test_r7_each_sqlite_error_has_a_named_reason(sr, world, monkeypatch, message, reason):
    _, root, _ = world

    def boom(path, **kw):
        raise (sqlite3.DatabaseError if reason == "corrupt" else sqlite3.OperationalError)(message)

    monkeypatch.setattr(sr, "connect_ro", boom)
    assert _refusal(sr, sr.open_shared, root, "sol").reason == reason


def test_r7_an_error_on_the_meta_read_is_named_too(sr, world, monkeypatch):
    _, root, _ = world
    real = sr.connect_ro

    class Conn:
        def __init__(self, c):
            self._c = c

        def execute(self, *a, **k):
            raise sqlite3.DatabaseError("database disk image is malformed")

        def close(self):
            self._c.close()

    monkeypatch.setattr(sr, "connect_ro", lambda p, **kw: Conn(real(p, **kw)))
    assert _refusal(sr, sr.open_shared, root, "sol").reason == "corrupt"


# --- R8: freshness --------------------------------------------------------------------------


def _aged(tmp_path, ago_s, interval=15):
    root = fx.make_root(tmp_path)
    built = fx.utcnow()
    fx.seed_seat(tmp_path, root, "sol", view="narrow", now=built, interval=interval)
    return root, built, built + timedelta(seconds=ago_s)


def test_r8_built_at_is_shown_and_a_fresh_snapshot_is_not_stale(sr, tmp_path):
    root, built, now = _aged(tmp_path, 15 * 60)  # one interval ago
    with sr.open_shared(root, "sol", now=now) as snap:
        assert snap.built_at == built.strftime("%Y-%m-%dT%H:%M:%SZ")
        assert snap.interval_minutes == 15
        assert snap.age_seconds == 15 * 60
        assert snap.stale is False and snap.future is False


def test_r8_three_intervals_ago_is_stale(sr, tmp_path):
    root, _, now = _aged(tmp_path, 3 * 15 * 60)
    with sr.open_shared(root, "sol", now=now) as snap:
        assert snap.stale is True


def test_r8_the_boundary_is_twice_the_interval_and_strictly_more_is_stale(sr, tmp_path):
    root, _, now = _aged(tmp_path, 2 * 15 * 60)
    with sr.open_shared(root, "sol", now=now) as snap:
        assert snap.stale is False  # exactly 2 intervals: not stale
    with sr.open_shared(root, "sol", now=now + timedelta(seconds=1)) as snap:
        assert snap.stale is True


def test_r8_one_and_a_half_intervals_is_not_stale(sr, tmp_path):
    root, _, now = _aged(tmp_path, int(1.5 * 15 * 60))
    with sr.open_shared(root, "sol", now=now) as snap:
        assert snap.stale is False  # a 1x threshold would call this stale


def test_r8_staleness_uses_that_snapshots_own_interval(sr, tmp_path):
    root, _, now = _aged(tmp_path, 3 * 60 * 60, interval=120)  # 3 h with a 2 h interval
    with sr.open_shared(root, "sol", now=now) as snap:
        assert snap.interval_minutes == 120 and snap.stale is False


def test_r8_a_built_at_in_the_future_is_flagged_not_called_fresh(sr, tmp_path):
    root, built, _ = _aged(tmp_path, 0)
    with sr.open_shared(root, "sol", now=built - timedelta(seconds=sr.FUTURE_SKEW_SECONDS + 60)) as snap:
        assert snap.future is True and snap.stale is False
        assert snap.age_seconds < 0
    # inside the skew it is just fresh
    with sr.open_shared(root, "sol", now=built - timedelta(seconds=sr.FUTURE_SKEW_SECONDS - 30)) as snap:
        assert snap.future is False


# --- R9: the own view's isolation ------------------------------------------------------------


def test_r9_a_good_own_file_opens_and_only_for_the_given_home(sr, world):
    _, root, seat = world
    with sr.open_own(seat.home) as snap:
        assert snap.kind == "own" and snap.view == "own"
        assert snap.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 6


def test_r9_no_own_file_is_not_a_refusal_it_is_not_published(sr, tmp_path):
    home, conn = fx.make_store(tmp_path, "h")
    with pytest.raises(sr.NotPublished):
        sr.open_own(home)
    (home / "snapshots").mkdir(mode=0o700)
    with pytest.raises(sr.NotPublished):
        sr.open_own(home)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o400, 0o604])
def test_r9_a_wrong_file_mode_is_refused_by_name(sr, world, mode):
    _, _, seat = world
    os.chmod(seat.own, mode)
    r = _refusal(sr, sr.open_own, seat.home)
    assert r.reason == "own_file_mode" and oct(mode) in r.detail


@pytest.mark.parametrize("mode", [0o750, 0o755, 0o770, 0o701, 0o500])
def test_r9_a_wrong_directory_mode_is_refused_by_name(sr, world, mode):
    _, _, seat = world
    os.chmod(seat.home / "snapshots", mode)
    try:
        r = _refusal(sr, sr.open_own, seat.home)
        assert r.reason == "own_dir_mode"
    finally:
        os.chmod(seat.home / "snapshots", 0o700)


def test_r9_a_symlinked_snapshots_directory_is_refused(sr, world):
    tmp, _, seat = world
    real = seat.home / "snapshots"
    os.rename(real, str(tmp / "moved-snapshots"))
    os.symlink(str(tmp / "moved-snapshots"), str(real))
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_dir_symlink"


def test_r9_a_symlinked_own_file_is_refused(sr, world):
    tmp, _, seat = world
    os.rename(seat.own, str(tmp / "elsewhere.db"))
    os.symlink(str(tmp / "elsewhere.db"), seat.own)
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_symlink"


def test_r9_a_hard_linked_own_file_is_refused(sr, world):
    tmp, _, seat = world
    os.link(seat.own, str(tmp / "second.db"))
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_hardlinks"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", ".bak", ".anything"])
def test_r9_a_sibling_starting_with_own_db_refuses_by_prefix(sr, world, suffix):
    _, _, seat = world
    Path(str(seat.own) + suffix).write_text("x")
    r = _refusal(sr, sr.open_own, seat.home)
    assert r.reason == "own_sidecar"


def test_r9_an_own_file_owned_by_another_uid_is_refused(sr, world, monkeypatch):
    _, _, seat = world
    _spoof_uid(monkeypatch, {seat.own: UID + 3})
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_owner"


def test_r9_a_snapshots_directory_owned_by_another_uid_is_refused(sr, world, monkeypatch):
    _, _, seat = world
    _spoof_uid(monkeypatch, {str(seat.home / "snapshots"): UID + 3})
    assert _refusal(sr, sr.open_own, seat.home).reason == "own_dir_owner"


def test_r9_the_file_owner_must_equal_the_snapshots_directorys_owner_as_well_as_viz(
        sr, world, monkeypatch):
    """[A]: both are checked against viz's uid AND against each other. Viz runs as a uid that
    differs from the real owner of both: refused, and the file is not the only check."""
    _, _, seat = world
    r = _refusal(sr, sr.open_own, seat.home, uid=UID + 9)
    assert r.reason in ("own_dir_owner", "home_owner")


def test_r9_the_chain_from_the_home_down_is_walked_every_component(sr, world):
    """[A]: home real dir, owned by viz, no group/other write; the first violation is named."""
    _, _, seat = world
    os.chmod(seat.home, 0o775)
    try:
        r = _refusal(sr, sr.open_own, seat.home)
        assert r.reason == "home_writable" and str(seat.home) in r.detail
    finally:
        os.chmod(seat.home, 0o755)


def test_r9_a_home_owned_by_another_uid_is_refused_even_with_every_leaf_owned_by_viz(
        sr, world, monkeypatch):
    _, _, seat = world
    _spoof_uid(monkeypatch, {str(seat.home): UID + 3})
    assert _refusal(sr, sr.open_own, seat.home).reason == "home_owner"


def test_r9_a_symlinked_home_is_refused(sr, world):
    tmp, _, seat = world
    link = tmp / "home-link"
    link.symlink_to(seat.home)
    assert _refusal(sr, sr.open_own, link).reason == "home_symlink"


def test_r9_the_own_open_goes_through_connect_ro_immutable(sr, world, monkeypatch):
    _, _, seat = world
    calls = []
    real = sr.connect_ro
    monkeypatch.setattr(sr, "connect_ro", lambda p, **kw: calls.append((str(p), kw)) or real(p, **kw))
    with sr.open_own(seat.home):
        pass
    assert calls == [(str(seat.own), {"immutable": True})]
    assert sorted(os.listdir(seat.home / "snapshots")) == [".gitignore", "own.db"]


def test_r9_no_other_seats_own_file_is_ever_looked_for(sr, tmp_path, monkeypatch):
    root = fx.make_root(tmp_path)
    a = fx.seed_seat(tmp_path, root, "aaa", view="narrow", own=True)
    b = fx.seed_seat(tmp_path, root, "bbb", view="narrow", own=True)
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *x, **k: seen.append(str(x[0])) or real(*x, **k))
    with sr.open_shared(root, "bbb"):
        pass
    sr.list_seats(root)
    assert seen and not any("own.db" in s for s in seen)


# --- R10: one source for the accepted views ------------------------------------------------


def test_r10_the_accepted_set_derives_from_the_publishers_constants(sr):
    acc = sr.accepted_versions()
    assert nr.SCHEMA_VERSION in acc["narrow"]
    assert views.FULL_SCHEMA_VERSION in acc["full"]
    assert views.OWN_SCHEMA_VERSION in acc["own"]
    assert acc["narrow"] == {nr.SCHEMA_VERSION - 1, nr.SCHEMA_VERSION} - {0}
    assert acc["full"] == {views.FULL_SCHEMA_VERSION - 1, views.FULL_SCHEMA_VERSION} - {0}
    assert acc["own"] == {views.OWN_SCHEMA_VERSION - 1, views.OWN_SCHEMA_VERSION} - {0}
    assert set(acc) == {"narrow", "full", "own"}
    assert set(acc) == {nr.VIEW} | set(views.VIEW_SPECS)


def test_r10_a_bumped_constant_moves_the_accepted_set(sr, monkeypatch):
    # Patch the module objects the READER holds, not the ones this file imported at collection: a
    # test using `fresh_module()` purges `engram_*` from sys.modules, after which the reader's
    # `_Publisher` can load a different module object than the one imported here.
    monkeypatch.setattr(sr._nr._load(), "SCHEMA_VERSION", 9)
    monkeypatch.setattr(sr._views._load(), "FULL_SCHEMA_VERSION", 6)
    monkeypatch.setattr(sr._views._load(), "OWN_SCHEMA_VERSION", 4)
    acc = sr.accepted_versions()
    assert acc["narrow"] == {8, 9} and acc["full"] == {5, 6} and acc["own"] == {3, 4}


def test_r10_the_reader_declares_no_schema_number_of_its_own(sr):
    import ast
    src = Path(sr.__file__).read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and "VERSION" in t.id.upper():
                    assert not isinstance(node.value, ast.Constant), t.id
    assert "engram_snapshot_narrow" in src and "engram_snapshot_views" in src


# --- R11: the descriptor checks ---------------------------------------------------------------


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r11_a_mismatch_found_on_the_descriptor_is_its_own_named_reason(
        sr, world, monkeypatch, which):
    """[D] lstat said fine, then the opened descriptor says otherwise (a swap between the two):
    named `changed_after_check`, never a SQLite error."""
    _, root, seat = world
    orig = os.fstat

    def bad(fd):
        st = orig(fd)
        lst = list(st)
        lst[3] = 2  # st_nlink
        return os.stat_result(lst)

    monkeypatch.setattr(os, "fstat", bad)
    if which == "shared":
        r = _refusal(sr, sr.open_shared, root, "sol")
    else:
        r = _refusal(sr, sr.open_own, seat.home)
    assert r.reason == "changed_after_check"


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r11_the_file_is_opened_with_o_nofollow(sr, world, monkeypatch, which):
    _, root, seat = world
    flags = []
    real = os.open

    def spy(path, fl, *a, **k):
        flags.append((str(path), fl))
        return real(path, fl, *a, **k)

    monkeypatch.setattr(os, "open", spy)
    if which == "shared":
        with sr.open_shared(root, "sol"):
            pass
        target = os.path.join(root, "sol", "latest.db")
    else:
        with sr.open_own(seat.home):
            pass
        target = str(seat.own)
    mine = [fl for p, fl in flags if p == target]
    assert mine and all(fl & os.O_NOFOLLOW for fl in mine)


def test_r9_the_home_is_compared_to_viz_uid_not_to_its_parent_directorys_owner(
        sr, world, monkeypatch):
    """A home and its parent both owned by a uid that is not viz's: refused. A check that
    compares the home to its neighbour (or to the root) accepts it."""
    _, _, seat = world
    _spoof_uid(monkeypatch, {str(seat.home): UID + 3, str(seat.home.parent): UID + 3})
    assert _refusal(sr, sr.open_own, seat.home).reason == "home_owner"


# --- R12: slice 4 round 3 -- the open's flags, the three checks that survived their mutants ----


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r12_the_file_is_opened_without_blocking_on_a_fifo_swapped_in(sr, world, monkeypatch, which):
    """F3: a file swapped for a FIFO between the lstat and the open must not block a request
    thread; the descriptor's fstat check then refuses it. O_NONBLOCK and O_NOFOLLOW, both."""
    _, root, seat = world
    flags = []
    real = os.open

    def spy(path, fl, *a, **k):
        flags.append((str(path), fl))
        return real(path, fl, *a, **k)

    monkeypatch.setattr(os, "open", spy)
    if which == "shared":
        with sr.open_shared(root, "sol"):
            pass
        target = os.path.join(root, "sol", "latest.db")
    else:
        with sr.open_own(seat.home):
            pass
        target = str(seat.own)
    mine = [fl for p, fl in flags if p == target]
    assert mine, flags
    assert all(fl & os.O_NONBLOCK and fl & os.O_NOFOLLOW for fl in mine), mine


def _meta_rows(path, n):
    """Leave exactly `n` snapshot_meta rows (a copy of the one the writer made)."""
    c = sqlite3.connect(path)
    have = c.execute("SELECT COUNT(*) FROM snapshot_meta").fetchone()[0]
    if n == 0:
        c.execute("DELETE FROM snapshot_meta")
    else:
        for _ in range(n - have):
            c.execute("INSERT INTO snapshot_meta SELECT * FROM snapshot_meta LIMIT 1")
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM snapshot_meta").fetchone()[0] == n
    c.close()


@pytest.mark.parametrize("n", [0, 2, 3])
def test_r12_a_snapshot_meta_that_does_not_hold_exactly_one_row_is_refused(sr, world, n):
    """F4 (a): the reason is `snapshot_meta_rows` for zero, two and three rows alike."""
    _, root, _ = world
    _meta_rows(os.path.join(root, "sol", "latest.db"), n)
    r = _refusal(sr, sr.open_shared, root, "sol")
    assert r.reason == "snapshot_meta_rows" and str(n) in r.detail


def _swap_for_another_inode_after_the_meta_read(sr, monkeypatch, path):
    """After the real meta read, move the file aside (same inode, same link count, so the
    descriptor's own fstat still agrees) and put a copy -- another inode -- at the name."""
    import shutil
    real = sr._read_meta

    def swapping(conn, p, kind, now):
        snap = real(conn, p, kind, now)
        os.rename(path, path + ".moved")
        shutil.copyfile(path + ".moved", path)
        os.chmod(path, os.lstat(path + ".moved").st_mode & 0o7777)
        return snap

    monkeypatch.setattr(sr, "_read_meta", swapping)


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r12_a_name_that_points_at_another_inode_after_the_read_is_refused(
        sr, world, monkeypatch, which):
    """F4 (b): the post-read lstat comparison is its own check. The descriptor still agrees with
    the first lstat (it is the moved-aside file), so only comparing the NAME again catches it."""
    _, root, seat = world
    if which == "shared":
        path = os.path.join(root, "sol", "latest.db")
        _swap_for_another_inode_after_the_meta_read(sr, monkeypatch, path)
        r = _refusal(sr, sr.open_shared, root, "sol")
    else:
        _swap_for_another_inode_after_the_meta_read(sr, monkeypatch, str(seat.own))
        r = _refusal(sr, sr.open_own, seat.home)
    assert r.reason == "changed_after_check" and "replaced" in r.detail


def test_r12_the_inode_comparison_after_the_read_is_not_a_device_only_comparison(
        sr, world, monkeypatch):
    """The swapped-in copy lives on the same device: a device-only comparison would pass it."""
    _, root, _ = world
    path = os.path.join(root, "sol", "latest.db")
    before = os.lstat(path)
    _swap_for_another_inode_after_the_meta_read(sr, monkeypatch, path)
    _refusal(sr, sr.open_shared, root, "sol")
    after = os.lstat(path)
    assert after.st_dev == before.st_dev and after.st_ino != before.st_ino


@pytest.mark.parametrize("name", ["sol\n", "sol ", "so\x00l", "sol\r", "\nsol"])
def test_r12_a_name_with_a_trailing_newline_space_or_nul_is_refused_at_open_shared(
        sr, tmp_path, name):
    """F4 (c): `\\Z`, not `$`: `$` accepts a trailing newline."""
    root = fx.make_root(tmp_path)
    if "\x00" not in name:
        os.mkdir(os.path.join(root, name))  # a real directory, so only the name check stops it
    assert _refusal(sr, sr.open_shared, root, name).reason == "name"


def test_r12_a_directory_named_with_a_trailing_newline_is_refused_in_list_seats(sr, tmp_path):
    root = fx.make_root(tmp_path)
    os.mkdir(os.path.join(root, "sol\n"))
    os.mkdir(os.path.join(root, "sol"))
    by = {e.name: e for e in sr.list_seats(root)}
    assert by["sol\n"].refusal is not None and by["sol\n"].refusal.reason == "name"
    assert by["sol"].refusal is None


def test_r12_the_name_pattern_ends_with_end_of_string_not_dollar(sr):
    assert sr.NAME_RE.pattern.endswith("\\Z")
    assert sr.NAME_RE.fullmatch("sol") and not sr.NAME_RE.fullmatch("sol\n")
    assert sr.NAME_RE.match("sol") and not sr.NAME_RE.match("sol\n")


# --- R13: a symlinked component anywhere in the given root path (F6) -----------------------

REMEDY = "is a symlink; resolve the path and pass the real path"


def _lnk(tmp_path, name="lnk", target="real"):
    (tmp_path / target).mkdir(exist_ok=True)
    os.symlink(str(tmp_path / target), str(tmp_path / name))
    return str(tmp_path / name)


def test_r13_a_clean_path_with_no_symlink_passes(sr, tmp_path):
    root = fx.make_root(tmp_path)
    sr.check_root(root)
    sr.check_root(root + "/./")  # a `.` component is the same directory by any reading


def test_r13_a_symlink_in_the_last_but_one_component_is_refused_and_named(sr, tmp_path):
    lnk = _lnk(tmp_path)
    fx.make_root(tmp_path / "real")
    r = _refusal(sr, sr.check_root, lnk + "/snaproot")
    assert r.reason == "root_path_symlink"
    assert f"root path component {lnk} {REMEDY}" in r.detail


def test_r13_a_symlink_in_a_middle_component_is_refused_and_named(sr, tmp_path):
    lnk = _lnk(tmp_path)
    (tmp_path / "real" / "deeper").mkdir()
    fx.make_root(tmp_path / "real" / "deeper")
    r = _refusal(sr, sr.check_root, lnk + "/deeper/snaproot")
    assert r.reason == "root_path_symlink"
    assert f"root path component {lnk} {REMEDY}" in r.detail


def test_r13_a_symlink_in_the_first_component_is_refused_and_named(sr, tmp_path, monkeypatch):
    """The first component below `/` cannot be made a symlink in a test, so it is reported as
    one by an lstat wrapper: the walk must start at `/` and name it."""
    root = fx.make_root(tmp_path)
    first = "/" + os.path.abspath(root).split(os.sep)[1]
    real = os.lstat

    def fake(path, *a, **k):
        st = real(path, *a, **k)
        if os.fspath(path) == first:
            lst = list(st)
            lst[0] = stat_mod.S_IFLNK | 0o777
            return os.stat_result(lst)
        return st

    import stat as stat_mod
    monkeypatch.setattr(os, "lstat", fake)
    r = _refusal(sr, sr.check_root, root)
    assert r.reason == "root_path_symlink" and f"root path component {first} {REMEDY}" in r.detail


def test_r13_the_first_symlink_is_the_one_named_not_a_later_one(sr, tmp_path):
    (tmp_path / "t1").mkdir()
    (tmp_path / "t2").mkdir()
    fx.make_root(tmp_path / "t2")
    os.symlink(str(tmp_path / "t2"), str(tmp_path / "t1" / "second"))
    os.symlink(str(tmp_path / "t1"), str(tmp_path / "first"))
    given = str(tmp_path / "first" / "second" / "snaproot")
    r = _refusal(sr, sr.check_root, given)
    assert f"component {tmp_path / 'first'} {REMEDY}" in r.detail
    assert f"component {tmp_path / 'first' / 'second'} " not in r.detail


def test_r13_a_symlinked_root_itself_keeps_its_own_reason(sr, tmp_path):
    real = fx.make_root(tmp_path, "real")
    os.symlink(real, str(tmp_path / "link"))
    assert _refusal(sr, sr.check_root, str(tmp_path / "link")).reason == "root_symlink"


def test_r13_a_missing_component_is_a_named_refusal_never_a_traceback(sr, tmp_path):
    r = _refusal(sr, sr.check_root, str(tmp_path / "nope" / "snaproot"))
    assert r.reason == "root_missing" and str(tmp_path / "nope") in r.detail


def test_r13_the_symlink_is_never_followed_by_the_rest_of_the_checks(sr, tmp_path, monkeypatch):
    lnk = _lnk(tmp_path)
    fx.make_root(tmp_path / "real")
    seen = []
    real = os.lstat
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: seen.append(os.fspath(p)) or real(p, *a, **k))
    _refusal(sr, sr.check_root, lnk + "/snaproot")
    assert not any(p.startswith(str(tmp_path / "real")) for p in seen), seen


@pytest.mark.parametrize("fn", ["list_seats", "open_shared"])
def test_r13_discovery_and_open_refuse_a_symlinked_root_path_too(sr, tmp_path, fn):
    lnk = _lnk(tmp_path)
    fx.make_root(tmp_path / "real")
    args = (lnk + "/snaproot",) + (("sol",) if fn == "open_shared" else ())
    assert _refusal(sr, getattr(sr, fn), *args).reason == "root_path_symlink"


# --- R14: the boundary ancestor's own mode (F10) -----------------------------------------------


def _foreign_parent(sr, tmp_path, monkeypatch, mode):
    root = fx.make_root(tmp_path)
    parent = tmp_path
    _spoof_uid(monkeypatch, {str(parent): UID + 1})  # the first ancestor owned by someone else
    os.chmod(parent, mode)
    return root, parent


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757, 0o722])
def test_r14_a_boundary_ancestor_writable_and_not_sticky_is_refused_and_named(
        sr, tmp_path, monkeypatch, mode):
    root, parent = _foreign_parent(sr, tmp_path, monkeypatch, mode)
    r = _refusal(sr, sr.check_root, root)
    assert r.reason == "ancestor_writable" and str(parent) in r.detail


@pytest.mark.parametrize("mode", [0o1777, 0o1775, 0o1757])
def test_r14_a_boundary_ancestor_writable_and_sticky_is_accepted(sr, tmp_path, monkeypatch, mode):
    root, _ = _foreign_parent(sr, tmp_path, monkeypatch, mode)
    sr.check_root(root)


@pytest.mark.parametrize("mode", [0o755, 0o700, 0o750, 0o1755])
def test_r14_a_boundary_ancestor_that_is_not_writable_is_accepted(sr, tmp_path, monkeypatch, mode):
    root, _ = _foreign_parent(sr, tmp_path, monkeypatch, mode)
    sr.check_root(root)


# --- R15: slice 4 round 3 fold -- the first descriptor check, the plan, the `..` component ------


@pytest.mark.parametrize("which", ["shared", "own"])
def test_r15_a_file_swapped_between_the_lstat_and_the_open_is_refused_before_any_sql(
        sr, world, monkeypatch, which, tmp_path):
    """A-4: [D]'s order is the point. The file is replaced after the `lstat` checks and before the
    `open`; the descriptor's first `fstat` compare refuses it as `changed_after_check` BEFORE SQLite
    reads a byte. Without that first compare the non-database swapped in reaches SQLite and
    surfaces as `not_a_database` (a FIFO or other file would surface as a classifier or SQLite
    reason), after statements have run."""
    _, root, seat = world
    target = os.path.join(root, "sol", "latest.db") if which == "shared" else str(seat.own)
    mode = os.stat(target).st_mode & 0o7777
    connected, statements = [], []
    real_connect, real_open = sr.connect_ro, os.open

    def spy_connect(path, **kw):
        connected.append(path)
        conn = real_connect(path, **kw)
        conn.set_trace_callback(statements.append)
        return conn

    swapped = []

    def swap_then_open(path, fl, *a, **k):
        if str(path) == target and not swapped:
            swapped.append(True)
            junk = tmp_path / "swapped-in"
            junk.write_bytes(b"this is not a database " * 40)
            os.chmod(junk, mode)
            os.replace(junk, target)
        return real_open(path, fl, *a, **k)

    monkeypatch.setattr(sr, "connect_ro", spy_connect)
    monkeypatch.setattr(os, "open", swap_then_open)
    r = _refusal(sr, sr.open_shared, root, "sol") if which == "shared" else _refusal(
        sr, sr.open_own, seat.home)
    assert swapped, "the swap hook never ran"
    assert r.reason == "changed_after_check", (r.reason, r.detail)
    assert connected == [] and statements == [], (connected, statements)


def test_r15_a_plan_that_cannot_be_read_says_so_not_not_published_yet(sr, world, monkeypatch):
    """A-5: `resolve_seat` over a seat whose own file is absent and whose publish plan raises: the
    note says the plan could not be read; "not published yet" is a claim about the seat that this
    code does not know."""
    _, root, seat = world
    os.unlink(seat.own)

    def boom(home):
        raise RuntimeError("config.json is unreadable")

    monkeypatch.setattr(sr._views, "plan_from_home", boom)
    res = sr.resolve_seat(root, "sol", is_own=True, home=seat.home)
    text = " ".join(res.notes)
    assert "plan could not be read" in text, res.notes
    assert "not published yet" not in text, res.notes
    assert "unreadable" not in text  # the exception's own text is not put on the page


def test_r15_a_plan_that_reads_and_says_not_off_is_still_not_published_yet(sr, world):
    """The sentence stays for the case it is true of: the plan read fine and the seat publishes."""
    _, root, seat = world
    os.unlink(seat.own)
    res = sr.resolve_seat(root, "sol", is_own=True, home=seat.home)
    assert any("not published yet" in n for n in res.notes), res.notes


@pytest.fixture
def dotdot(tmp_path):
    """<t>/lnk -> <t>/elsewhere/deep, so `<t>/lnk/../snaproot` is `<t>/snaproot` to a lexical
    normalization and `<t>/elsewhere/snaproot` to the kernel (the planted tree)."""
    (tmp_path / "elsewhere" / "deep").mkdir(parents=True)
    os.symlink(str(tmp_path / "elsewhere" / "deep"), str(tmp_path / "lnk"))
    good = fx.make_root(tmp_path)  # <t>/snaproot: what the check would normalize to
    planted = fx.make_root(tmp_path / "elsewhere")  # <t>/elsewhere/snaproot: what the kernel opens
    return good, planted, str(tmp_path / "lnk" / ".." / "snaproot")


@pytest.mark.parametrize("fn", ["check_root", "list_seats", "open_shared"])
def test_r15_a_root_path_with_a_dotdot_component_is_refused_by_name(sr, dotdot, fn):
    """R-sugg-3: `check_root` made the path absolute (collapsing `..` lexically, so it checked
    `<t>/snaproot`) while `scandir` and `open` walked the path as given (the kernel resolves `..`
    after the symlink: `<t>/elsewhere/snaproot`). Two paths, one check. A `..` component is refused,
    by name, at every entry point."""
    good, planted, given = dotdot
    args = (given,) + (("sol",) if fn == "open_shared" else ())
    r = _refusal(sr, getattr(sr, fn), *args)
    assert r.reason == "root_path_dotdot", (r.reason, r.detail)
    assert ".." in r.detail and "resolve the path" in r.detail


def test_r15_the_planted_tree_is_never_listed_through_a_dotdot_path(sr, dotdot, monkeypatch):
    good, planted, given = dotdot
    scanned = []
    real = os.scandir
    with monkeypatch.context() as m:
        m.setattr(os, "scandir", lambda p=".": scanned.append(str(p)) or real(p))
        _refusal(sr, sr.list_seats, given)
    assert scanned == [], scanned


def test_r15_a_path_without_dotdot_is_unchanged(sr, dotdot):
    good, planted, given = dotdot
    sr.check_root(good)  # the real root still passes
    assert [e.name for e in sr.list_seats(good)] == []
