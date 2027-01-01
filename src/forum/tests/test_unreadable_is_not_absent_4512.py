"""#4512 (the rest of it): a store file that cannot be read is not a file that is absent.

Contract, stated first and asserted here (cells 1-9 below).

Recovery (``FileStore.recover_seq`` / ``recover_max_seq``) separates THREE outcomes
per scan entry, not two:

  1. vanished (ENOENT, the archive race): skipped, never counted;
  2. not a regular file, or a symlink: skipped, never counted (the store never
     writes a seq into one);
  3. a regular file that exists and could not be read: recovery is INCOMPLETE.

``recover_seq()`` returns ``SeqRecovery(hi, unreadable)`` with store-root-relative
names. ``recover_max_seq()`` keeps ``-> int`` and RAISES ``SeqRecoveryIncomplete``
rather than return an under-count as a plain number.

The server starts on an incomplete recovery, serves every read route, and HOLDS
allocation: every route that would allocate a seq answers 503 with a fixed body
(no path, no exception text) and writes nothing. ``/health`` says so. It clears
only by a restart with the file readable.

``read_project``: ``FileNotFoundError`` -> ``None``; every other read error
propagates; a name that exists but is not a regular file raises
``ProjectNotReadable``. ``init`` refuses over an unreadable or non-regular exact-id
file and leaves it untouched; a READABLE file whose frontmatter does not parse is
still replaced (the #4528 repair path).

Guard isolation: a cell for one guard must not also trip another, or it passes
through the wrong one. Cells 6 and 7 run with NO allocator hold (direct store /
direct ``projects.init`` with a fresh allocator), so only the read guard can
refuse; cell 8 is a GET, so the hold cannot be what answers; the held-app write
cells (3) seed the baton they write over readable, so the read guard cannot be
what answers there.

Identities are SYNTHETIC.
"""

import ast
import errno
import os
import re
import sqlite3
import stat
from pathlib import Path

import pytest

from forum.coordination import FileStore, SeqAllocator
from forum.coordination import projects as projects_mod
from forum.coordination import seq as seq_mod
from forum.coordination import store as store_mod
from forum.coordination import store_file
from forum.db import init_db
from forum.server import create_app

_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

HELD_BODY = {"error": "sequence allocation is held: a store file cannot be read"}
UNREADABLE_PROJECT_BODY = {"error": "project file cannot be read"}

DIRS = ("projects", "archive", "dm")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _baton_text(pid: str, seq: int) -> str:
    return (
        "---\n"
        f"project: {pid}\n"
        "title: t\n"
        "status: in-progress\n"
        "turn: ariadne\n"
        "turn_since: 2026-12-17T00:00:00Z\n"
        'turn_reason: "r"\n'
        'turn_by: "ariadne"\n'
        "participants: [ariadne, sol]\n"
        f"seq: {seq}\n"
        "---\n\n"
        f"# {pid}\n\n## Turn log\n\n- 2026-12-17T00:00:00Z initialized\n"
    )


def _make_db(tmp_path):
    db_path = str(tmp_path / "forum.db")
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.close()
    return db_path, str(tmp_path / "audit.jsonl")


def _app(tmp_path, root):
    db_path, audit_path = _make_db(tmp_path)
    app = create_app(db_path, audit_path, coord_root=str(root))
    app.config["TESTING"] = True
    return app


def _seed_readable(root: Path):
    """One readable file in each scan directory, with known seqs. Returns the max."""
    store = FileStore(root)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=10)
    arch = root / "archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "pool-old.md").write_text(_baton_text("pool-old", 7), encoding="utf-8")
    store.append_dm("ariadne", "sol", "hello", seq=12, ts="2026-12-17T00:00:00Z")
    return 12


def _plant_high(root: Path, where: str, seq: int = 500) -> Path:
    """A file in ``where`` carrying a seq HIGHER than every other file. Returns its path."""
    store = FileStore(root)
    if where == "projects":
        store.write_project("pool-hi", _baton_text("pool-hi", 0), seq=seq)
        return root / "projects" / "pool-hi.md"
    if where == "archive":
        (root / "archive").mkdir(parents=True, exist_ok=True)
        p = root / "archive" / "pool-hi.md"
        p.write_text(_baton_text("pool-hi", seq), encoding="utf-8")
        return p
    store.append_dm("ariadne", "borges", "high", seq=seq, ts="2026-12-17T00:00:00Z")
    return root / "dm" / "ariadne+borges.md"


def _make_unreadable(path: Path):
    if _IS_ROOT:
        pytest.skip("running as root: a mode-000 file is still readable here")
    os.chmod(path, 0)
    if os.access(path, os.R_OK):
        os.chmod(path, 0o600)
        pytest.skip("os.access says the mode-000 file is still readable (ACL or uid)")


def _restore(path: Path, mode: int = 0o644):
    os.chmod(path, mode)


def _snapshot(root: Path):
    """Names + bytes + modes of the whole tree (dirs by name + mode)."""
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = os.lstat(p)
        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISREG(st.st_mode) and os.access(p, os.R_OK):
            snap[rel] = (mode, p.read_bytes())
        else:
            snap[rel] = (mode, None)
    return snap


# ---------------------------------------------------------------------------
# Cell 1: an unreadable regular file in EACH scan directory
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("where", DIRS)
def test_c1_unreadable_file_makes_recovery_incomplete_and_holds_allocation(tmp_path, where):
    root = tmp_path / "home"
    readable_hi = _seed_readable(root)
    bad = _plant_high(root, where)
    rel = bad.relative_to(root).as_posix()
    _make_unreadable(bad)
    try:
        store = FileStore(root)
        rec = store.recover_seq()
        assert rec.unreadable == (rel,)
        assert rec.hi == readable_hi
        assert not any(str(root) in u for u in rec.unreadable)

        with pytest.raises(store_mod.SeqRecoveryIncomplete) as ei:
            store.recover_max_seq()
        assert ei.value.unreadable == (rel,)
        assert ei.value.hi == readable_hi

        client = _app(tmp_path, root).test_client()
        h = client.get("/health")
        assert h.status_code == 200
        body = h.get_json()
        assert body.get("allocation") == "held", body
        assert body.get("status") == "degraded", body
        assert str(root) not in h.get_data(as_text=True)
        assert "pool-hi" not in h.get_data(as_text=True)
        # Reads keep working: a board GET and a DM read of a readable thread.
        assert client.get("/api/board/projects").status_code == 200
        r = client.get("/api/dm/sol?agent=ariadne")
        assert r.status_code == 200
        assert [m["body"] for m in r.get_json()["messages"]] == ["hello"]
    finally:
        _restore(bad)


def test_c1_health_is_unchanged_when_nothing_is_held(tmp_path):
    root = tmp_path / "home"
    _seed_readable(root)
    body = _app(tmp_path, root).test_client().get("/health").get_json()
    assert "allocation" not in body
    assert body["status"] == "ok"


# ---------------------------------------------------------------------------
# Cell 2: entries that must NOT hold and must not appear in ``unreadable``
# ---------------------------------------------------------------------------
def _plant_nonreadable_kind(root: Path, where: str, kind: str, monkeypatch):
    """Plant one entry of ``kind`` named x.md in ``where``. Returns a cleanup fn."""
    if _IS_ROOT and kind in ("fifo_mode0", "dir_mode0"):
        # Root opens a mode-000 entry, so it would take the open-succeeds branch
        # instead of the lstat-after-failed-open branch these kinds are named for.
        pytest.skip("running as root: a mode-000 entry still opens, so the branch under test is not reached")
    d = root / where
    d.mkdir(parents=True, exist_ok=True)
    target = d / "x.md"
    if kind == "symlink":
        # Points at a real file carrying a HIGH seq: if the scan followed it, hi would jump.
        real = root / "elsewhere.md"
        if where == "dm":
            real.write_text(
                "--- seq=900 from=a to=b at=2026-12-17T00:00:00Z lines=1 ---\nx\n",
                encoding="utf-8",
            )
        else:
            real.write_text(_baton_text("x", 900), encoding="utf-8")
        os.symlink(real, target)
        return lambda: None
    if kind in ("fifo_open", "fifo_mode0"):
        os.mkfifo(target, 0o600 if kind == "fifo_open" else 0)
        return lambda: None
    if kind in ("dir_open", "dir_mode0"):
        target.mkdir(mode=0o755)
        if kind == "dir_mode0":
            os.chmod(target, 0)
            return lambda: os.chmod(target, 0o755)
        return lambda: None
    if kind == "vanished":
        gone = d / "gone.md"
        gone.write_text(
            _baton_text("gone", 900) if where != "dm"
            else "--- seq=900 from=a to=b at=2026-12-17T00:00:00Z lines=1 ---\nx\n",
            encoding="utf-8",
        )
        real_read = store_file._read_store_file_text

        def racing(path, *a, **kw):
            if Path(path) == gone:
                gone.unlink()  # the archive race: listed by glob, gone by the read
            return real_read(path, *a, **kw)

        monkeypatch.setattr(store_file, "_read_store_file_text", racing)
        return lambda: None
    raise AssertionError(kind)


@pytest.mark.parametrize("where", DIRS)
@pytest.mark.parametrize(
    "kind", ["symlink", "fifo_open", "fifo_mode0", "dir_open", "dir_mode0", "vanished"]
)
def test_c2_skipped_kinds_neither_hold_nor_appear_in_unreadable(tmp_path, monkeypatch, where, kind):
    root = tmp_path / "home"
    readable_hi = _seed_readable(root)
    cleanup = _plant_nonreadable_kind(root, where, kind, monkeypatch)
    try:
        store = FileStore(root)
        rec = store.recover_seq()
        assert rec.unreadable == (), (kind, where, rec)
        assert rec.hi == readable_hi, (kind, where, rec)
        assert store.recover_max_seq() == readable_hi
        monkeypatch.undo()
        client = _app(tmp_path, root).test_client()
        assert "allocation" not in client.get("/health").get_json()
    finally:
        cleanup()


# ---------------------------------------------------------------------------
# Cell 3: a held app answers 503 (fixed body) and writes NOTHING
# ---------------------------------------------------------------------------
def _flip_body():
    return {"agent": "ariadne", "to_agent": "sol", "reason": "r"}


def _init_body(pid):
    return {
        "agent": "ariadne", "project_id": pid, "title": "t", "status": "in-progress",
        "turn": "ariadne", "turn_reason": "r", "participants": ["ariadne", "sol"],
    }


@pytest.mark.parametrize("where", DIRS)
def test_c3_held_app_refuses_dm_flip_and_init_and_writes_nothing(tmp_path, where):
    root = tmp_path / "home"
    _seed_readable(root)
    bad = _plant_high(root, where)
    _make_unreadable(bad)
    try:
        client = _app(tmp_path, root).test_client()
        assert client.get("/health").get_json().get("allocation") == "held"
        before = _snapshot(root)

        responses = [
            client.post("/api/dm/sol", json={"agent": "ariadne", "body": "x"}),
            client.post("/api/projects/pool-a/flip", json=_flip_body()),
            client.post("/api/projects", json=_init_body("pool-new")),
        ]
        for r in responses:
            assert r.status_code == 503, (r.request.path, r.get_data(as_text=True))
            assert r.get_json() == HELD_BODY, r.request.path
            text = r.get_data(as_text=True)
            assert str(root) not in text
            assert bad.name not in text
            assert "pool-hi" not in text and "borges" not in text
        assert _snapshot(root) == before
    finally:
        _restore(bad)


# ---------------------------------------------------------------------------
# Cell 4: clearing -- readable again + a NEW app: allocation works, seq above the file's
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("where", DIRS)
def test_c4_restart_with_a_readable_file_clears_the_hold_and_seq_is_above_it(tmp_path, where):
    root = tmp_path / "home"
    _seed_readable(root)
    bad = _plant_high(root, where, seq=500)
    _make_unreadable(bad)
    try:
        held = _app(tmp_path, root).test_client()
        assert held.post("/api/dm/sol", json={"agent": "ariadne", "body": "x"}).status_code == 503
    finally:
        _restore(bad)
    client = _app(tmp_path, root).test_client()
    assert "allocation" not in client.get("/health").get_json()
    r = client.post("/api/dm/sol", json={"agent": "ariadne", "body": "after"})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["seq"] > 500


# ---------------------------------------------------------------------------
# Cell 5: SeqAllocator hold, unit
# ---------------------------------------------------------------------------
def test_c5_held_allocator_refuses_allocate_and_claim_without_bumping_seq():
    a = SeqAllocator(recover=lambda: 41)
    assert a.held is None
    a.hold("cannot read projects/x.md")
    assert a.held == "cannot read projects/x.md"
    with pytest.raises(seq_mod.AllocationHeld):
        with a.allocate():
            pytest.fail("allocate() body must not run while held")
    assert a._seq == 41 and a.current() == 41
    with pytest.raises(seq_mod.AllocationHeld):
        with a.locked() as claim:
            claim()
    assert a._seq == 41 and a.current() == 41
    assert not a._lock.locked(), "a refused allocation must release the lock"


def test_c5_locked_body_that_never_claims_is_unaffected_while_held():
    a = SeqAllocator(recover=lambda: 5)
    a.hold("r")
    with a.locked():
        pass  # an idempotent no-op: never claims
    assert a._seq == 5 and a.current() == 5
    assert not a._lock.locked()


def test_c5_hold_has_no_release_or_override():
    a = SeqAllocator()
    for name in ("release", "unhold", "clear", "unlock", "force", "override"):
        assert not hasattr(a, name), name
    assert not hasattr(seq_mod.AllocationHeld, "override")
    with pytest.raises(AttributeError):
        a.held = None  # read-only property


def test_c5_unheld_allocator_is_unchanged():
    a = SeqAllocator(recover=lambda: 3)
    with a.allocate() as s:
        assert s == 4
    with a.locked() as claim:
        assert claim() == 5
    assert a.current() == 5


# ---------------------------------------------------------------------------
# Cell 6: read_project directly on a FileStore (no app, no allocator)
# ---------------------------------------------------------------------------
def test_c6_read_project_missing_is_none(tmp_path):
    assert FileStore(tmp_path).read_project("pool-nope") is None


def test_c6_read_project_unreadable_regular_file_propagates_permission_error(tmp_path):
    store = FileStore(tmp_path)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=3)
    p = tmp_path / "projects" / "pool-a.md"
    _make_unreadable(p)
    try:
        with pytest.raises(PermissionError):
            store.read_project("pool-a")
    finally:
        _restore(p)


@pytest.mark.parametrize("kind", ["fifo", "dir"])
def test_c6_read_project_non_regular_file_raises_project_not_readable(tmp_path, kind):
    (tmp_path / "projects").mkdir()
    p = tmp_path / "projects" / "pool-a.md"
    os.mkfifo(p, 0o600) if kind == "fifo" else p.mkdir()
    with pytest.raises(store_mod.ProjectNotReadable) as ei:
        FileStore(tmp_path).read_project("pool-a")
    assert ei.value.project_id == "pool-a"
    assert ei.value.reason == "not a regular file"
    assert not isinstance(ei.value, OSError)


def test_c6_read_project_non_regular_with_mode_zero_open_failure_is_not_readable_either(tmp_path):
    # The open itself fails (EACCES on a mode-0 FIFO): lstat is what says "not a regular file".
    (tmp_path / "projects").mkdir()
    p = tmp_path / "projects" / "pool-a.md"
    os.mkfifo(p, 0)
    with pytest.raises(store_mod.ProjectNotReadable):
        FileStore(tmp_path).read_project("pool-a")


# ---------------------------------------------------------------------------
# Cell 7: init directly, with a NOT-held allocator
# ---------------------------------------------------------------------------
def _init_kwargs():
    return dict(
        title="t", status="in-progress", turn="ariadne",
        participants=["ariadne", "sol"], turn_reason="r",
    )


def test_c7_init_over_unreadable_baton_refuses_and_leaves_the_bytes(tmp_path):
    store = FileStore(tmp_path)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=3)
    p = tmp_path / "projects" / "pool-a.md"
    before = p.read_bytes()
    alloc = SeqAllocator(recover=lambda: 3)
    _make_unreadable(p)
    try:
        with pytest.raises(PermissionError):
            projects_mod.init(store, alloc, "pool-a", **_init_kwargs())
    finally:
        _restore(p)
    assert p.read_bytes() == before
    assert alloc.current() == 3 and alloc._seq == 3


def test_c7_init_over_a_fifo_at_the_id_refuses_and_leaves_it_untouched(tmp_path):
    store = FileStore(tmp_path)
    (tmp_path / "projects").mkdir()
    p = tmp_path / "projects" / "pool-a.md"
    os.mkfifo(p, 0o600)
    alloc = SeqAllocator()
    with pytest.raises(store_mod.ProjectNotReadable):
        projects_mod.init(store, alloc, "pool-a", **_init_kwargs())
    assert stat.S_ISFIFO(os.lstat(p).st_mode)
    assert alloc._seq == 0


def test_c7_init_over_a_readable_unparseable_file_still_repairs_it(tmp_path):
    store = FileStore(tmp_path)
    (tmp_path / "projects").mkdir()
    p = tmp_path / "projects" / "pool-a.md"
    p.write_text("no frontmatter here\n", encoding="utf-8")
    seq = projects_mod.init(store, SeqAllocator(), "pool-a", **_init_kwargs())
    assert seq == 1
    assert store.read_project("pool-a").startswith("---\nproject: pool-a\n")


def test_c7_init_over_a_missing_id_succeeds(tmp_path):
    store = FileStore(tmp_path)
    seq = projects_mod.init(store, SeqAllocator(), "pool-a", **_init_kwargs())
    assert seq == 1
    assert store.read_project("pool-a") is not None


# ---------------------------------------------------------------------------
# Cell 8: single-project route over an unreadable baton -> 503, not 404 (a GET)
# ---------------------------------------------------------------------------
def test_c8_single_project_get_over_unreadable_baton_is_503_fixed_body(tmp_path):
    root = tmp_path / "home"
    store = FileStore(root)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=3)
    p = root / "projects" / "pool-a.md"
    _make_unreadable(p)
    try:
        client = _app(tmp_path, root).test_client()
        r = client.get("/api/projects/pool-a")
        assert r.status_code == 503, r.get_data(as_text=True)
        assert r.get_json() == UNREADABLE_PROJECT_BODY
        assert str(root) not in r.get_data(as_text=True)
        assert client.get("/api/projects/pool-missing").status_code == 404
    finally:
        _restore(p)


def test_c8_single_project_get_over_a_fifo_is_503_not_404(tmp_path):
    root = tmp_path / "home"
    (root / "projects").mkdir(parents=True)
    os.mkfifo(root / "projects" / "pool-a.md", 0o600)
    r = _app(tmp_path, root).test_client().get("/api/projects/pool-a")
    assert r.status_code == 503, r.get_data(as_text=True)
    assert r.get_json() == UNREADABLE_PROJECT_BODY


def test_c8_listing_keeps_the_rule_of_4518_one_bad_entry_is_counted_not_fatal(tmp_path):
    root = tmp_path / "home"
    store = FileStore(root)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=3)
    store.write_project("pool-b", _baton_text("pool-b", 0), seq=4)
    bad = root / "projects" / "pool-b.md"
    _make_unreadable(bad)
    try:
        client = _app(tmp_path, root).test_client()
        body = client.get("/api/projects").get_json()
        assert [p["project_id"] for p in body["projects"]] == ["pool-a"]
        assert body["refused"] == 1
        assert client.get("/api/board/projects").get_json()["refused"] == 1
    finally:
        _restore(bad)


# ---------------------------------------------------------------------------
# Cell 9: current() in the held state serves the readable high-water
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("where", ["projects", "dm"])
def test_c9_held_feed_as_of_is_the_readable_hi_and_an_echoing_reader_skips_nothing(tmp_path, where):
    root = tmp_path / "home"
    readable_hi = _seed_readable(root)
    bad = _plant_high(root, where, seq=500)
    _make_unreadable(bad)
    try:
        client = _app(tmp_path, root).test_client()
        assert client.get("/health").get_json().get("allocation") == "held"
        board = client.get("/api/board/updates?since=0").get_json()
        assert board["as_of"] == readable_hi
        feed = client.get("/api/updates?agent=sol&since=0").get_json()
        assert feed["as_of"] == readable_hi
        # A reader that echoes as_of as `since` is served the same readable window
        # and nothing it has not seen: re-polling the cursor is idempotent.
        again = client.get(f"/api/board/updates?since={board['as_of']}").get_json()
        assert again["as_of"] == readable_hi and again["updates"] == []
        # A reader whose stored cursor is ABOVE the held as_of (the file was readable
        # before the restart) gets the LOWER as_of back: a repeat at worst, never a skip.
        high = client.get("/api/board/updates?since=500").get_json()
        assert high["as_of"] == readable_hi
    finally:
        _restore(bad)
    # After the restart with the file readable, the item the held forum could not
    # serve is seen by a reader that echoed the held as_of: nothing was skipped.
    client2 = _app(tmp_path, root).test_client()
    if where == "projects":
        ids = [u["project"] for u in client2.get(f"/api/board/updates?since={readable_hi}").get_json()["updates"]]
        assert "pool-hi" in ids
    else:
        ups = client2.get(f"/api/updates?agent=borges&since={readable_hi}").get_json()["updates"]
        assert [u["body"] for u in ups if u["kind"] == "dm"] == ["high"]


# ---------------------------------------------------------------------------
# Sweep: every caller of ``_scan_text`` handles the unreadable sentinel
# ---------------------------------------------------------------------------
def test_sweep_every_scan_text_caller_names_the_unreadable_sentinel():
    src = Path(store_file.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    callers = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "_scan_text"):
                    callers.append(fn)
                    break
    assert {f.name for f in callers} >= {"scan_projects", "recover_seq"}, [f.name for f in callers]
    for fn in callers:
        names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
        assert "_UNREADABLE" in names, f"{fn.name} calls _scan_text but never handles _UNREADABLE"
        assert "_VANISHED" in names, f"{fn.name} calls _scan_text but never handles _VANISHED"


def test_sweep_scan_projects_counts_an_unreadable_regular_file_as_refused(tmp_path):
    store = FileStore(tmp_path)
    store.write_project("pool-a", _baton_text("pool-a", 0), seq=3)
    store.write_project("pool-b", _baton_text("pool-b", 0), seq=4)
    bad = tmp_path / "projects" / "pool-b.md"
    _make_unreadable(bad)
    try:
        scan = store.scan_projects(active_only=False)
    finally:
        _restore(bad)
    assert [r.project_id for r in scan.records] == ["pool-a"]
    assert scan.refused == 1


# ---------------------------------------------------------------------------
# No allocator path swallows or rewrites AllocationHeld
# ---------------------------------------------------------------------------
def test_held_exception_is_not_an_oserror_or_valueerror():
    # A subclass of either would be eaten by the OSError/ValueError handlers
    # already on the write routes (init's ``except OSError``, InvalidDmPath).
    assert issubclass(seq_mod.AllocationHeld, Exception)
    assert not issubclass(seq_mod.AllocationHeld, (OSError, ValueError))
    assert not issubclass(store_mod.ProjectNotReadable, (OSError, ValueError))
    assert re.fullmatch(r"[A-Za-z]+", seq_mod.AllocationHeld.__name__)


# ---------------------------------------------------------------------------
# Review round 1: the stderr line, and the tagged-only OSError guard
# ---------------------------------------------------------------------------
def test_held_startup_prints_one_stderr_line_naming_the_file(tmp_path, capsys):
    root = tmp_path / "home"
    _seed_readable(root)
    bad = _plant_high(root, "projects")
    _make_unreadable(bad)
    try:
        capsys.readouterr()
        _app(tmp_path, root)
        lines = [ln for ln in capsys.readouterr().err.splitlines()
                 if ln.startswith("[forum] seq allocation HELD")]
        assert len(lines) == 1, lines
        assert "projects/pool-hi.md" in lines[0]
        assert str(root) not in lines[0]
    finally:
        _restore(bad)


def test_a_newline_in_a_file_name_cannot_forge_a_second_held_line(tmp_path, capsys):
    root = tmp_path / "home"
    _seed_readable(root)
    evil = root / "projects" / "evil\n[forum] seq allocation HELD: cannot read fake.md"
    evil.write_text(_baton_text("evil", 99), encoding="utf-8")
    _make_unreadable(evil)
    try:
        capsys.readouterr()
        _app(tmp_path, root)
        err_lines = capsys.readouterr().err.splitlines()
        held = [ln for ln in err_lines if ln.startswith("[forum] seq allocation HELD")]
        assert len(held) == 1, held
        assert not any(ln.startswith("[forum] seq allocation HELD: cannot read fake.md")
                       for ln in err_lines), err_lines
    finally:
        _restore(evil)


def test_an_untagged_oserror_is_not_reported_as_an_unreadable_project(tmp_path, monkeypatch):
    # The OSError handler sees every unhandled OSError in the app; only one the
    # store's project read tagged may become the 503 "project file cannot be read".
    # A full disk on a baton write is such an unrelated OSError.
    root = tmp_path / "home"
    _seed_readable(root)
    app = _app(tmp_path, root)
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.config["TESTING"] = False

    def disk_full(*a, **kw):
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(store_file, "_atomic_write", disk_full)
    r = app.test_client().post("/api/projects", json=_init_body("pool-new"))
    assert r.status_code == 500, (r.status_code, r.get_data(as_text=True))
    assert "project file cannot be read" not in r.get_data(as_text=True)
