"""The contract of `_copied_store`: an opted-in test file gets a COPY of one empty store instead of a
fresh one-time set-up for every store it builds.

The cells (numbered as in the helper's docstring):

  1  a copied store equals a fresh one, with and without the vector table, for a plain connection, a
     WAL connection, an owner's call and `_get_db`;
  2  a store that is not an empty file store goes to the real function;
  3  writing into one copied store changes neither the template nor the next copy;
  4  different keys never share a template;
  5  a failing copy raises;
  6  after the test the real function is back, also when the test fails;
  7  who copies is a closed list;
  8  the set-up tests stay fresh;
  9  each listed file really copies.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

import _copied_store as cs
import engram_core

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
#: Columns that hold the time of the set-up, so two stores never agree on them.
TIME_COLUMNS = {("embedding_restore_state", "updated_at")}


@pytest.fixture(autouse=True)
def _own_templates(monkeypatch):
    """Every cell starts with no template and no count, so what it sees is its own doing."""
    monkeypatch.setattr(cs, "_templates", {})
    monkeypatch.setattr(cs, "COUNTS", {})


@pytest.fixture
def stores(tmp_path):
    """`stores(name)` opens a connection on a new, empty store file; every one is closed afterwards."""
    opened = []

    def make(name, *, vector=False, wal=False):
        conn = sqlite3.connect(str(tmp_path / f"{name}.db"))
        opened.append(conn)
        conn.row_factory = sqlite3.Row
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        if vector:
            _load_vector(conn)
        return conn

    yield make
    for conn in opened:
        conn.close()


def _load_vector(conn):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    if not hasattr(conn, "enable_load_extension") or not engram_core._VEC_BACKEND_AVAILABLE:
        pytest.skip("this Python cannot load the vector extension")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def _setup(conn, outcome=None, **kwargs):
    """Call whatever `engram_core` holds now, the way its callers do."""
    if outcome is None:
        return engram_core._run_db_one_time_setup(conn, **kwargs)
    return engram_core._run_db_one_time_setup(conn, outcome, **kwargs)


def _state(conn):
    """Everything a test can read from a store, time columns left out."""
    out = {"sqlite_master": sorted(
        tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))}
    for pragma in ("user_version", "application_id", "page_size", "journal_mode"):
        out[pragma] = conn.execute(f"PRAGMA {pragma}").fetchone()[0]
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        keep = [c for c in columns if (table, c) not in TIME_COLUMNS]
        out[f"rows of {table}"] = sorted(
            (tuple(r) for r in conn.execute(f'SELECT {", ".join(keep)} FROM "{table}"')), key=repr)
    return out


def _counts():
    total = {"copies": 0, "built": 0, "passed": 0}
    for one in cs.COUNTS.values():
        for key, value in one.items():
            total[key] += value
    return total


class Spy:
    """Stands where the real function stands: records every call, then runs `then` (the real one)."""

    def __init__(self, then=None, returns="SENTINEL"):
        self.calls = []
        self.then = then if then is not None else engram_core._run_db_one_time_setup
        self.returns = returns

    def __call__(self, conn, outcome=None, **kwargs):
        self.calls.append((conn, outcome, kwargs))
        if outcome is None:
            self.then(conn, **kwargs)
        else:
            self.then(conn, outcome, **kwargs)
        return self.returns


def _spy(monkeypatch, **kw) -> Spy:
    spy = Spy(**kw)
    monkeypatch.setattr(engram_core, "_run_db_one_time_setup", spy)
    cs.install(monkeypatch, engram_core, "cell")
    return spy


# -- 1: a copy equals a fresh store -----------------------------------------------------------------

@pytest.mark.parametrize("vector", [False, True], ids=["no-vector", "vector"])
@pytest.mark.parametrize("wal", [False, True], ids=["rollback-journal", "wal"])
@pytest.mark.parametrize("owner", [False, True], ids=["plain", "owner"])
def test_1_a_copy_equals_a_fresh_store(monkeypatch, stores, vector, wal, owner):
    kwargs = {"via_owner_conn": True} if owner else {}
    fresh, first, copy = (stores(n, vector=vector, wal=wal) for n in ("fresh", "first", "copy"))
    fresh_outcome, copy_outcome = ({}, {}) if owner else (None, None)
    fresh_value = _setup(fresh, fresh_outcome, **kwargs)
    cs.install(monkeypatch, engram_core, "cell")
    _setup(first, {} if owner else None, **kwargs)
    before = engram_core._now()
    value = _setup(copy, copy_outcome, **kwargs)
    assert _counts() == {"copies": 1, "built": 1, "passed": 0}
    assert value == fresh_value and value is not None
    assert copy_outcome == fresh_outcome
    assert _state(copy) == _state(fresh)
    assert copy.in_transaction is False
    has_vector = copy.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_nodes'").fetchone()
    assert (has_vector is not None) == vector
    for row in copy.execute("SELECT name FROM sqlite_master WHERE name = 'embedding_restore_state'").fetchall():
        stamp = copy.execute("SELECT updated_at FROM embedding_restore_state").fetchone()[0]
        assert stamp >= before, "the copy carries the template's time, not its own"
    assert owner or copy.execute("SELECT 1 FROM sqlite_master WHERE name = 'embedding_restore_state'").fetchone()


def test_1_a_copy_equals_a_fresh_store_opened_by_get_db(monkeypatch, tmp_path):
    saved = engram_core.DATA_DIR
    conns, states = [], {}
    try:
        for name in ("fresh", "first", "copy"):
            if name == "first":
                cs.install(monkeypatch, engram_core, "cell")
            home = tmp_path / name
            home.mkdir()
            (home / "knowledge.db").touch()
            monkeypatch.setenv("ENGRAM_HOME", str(home))
            engram_core._configure_paths(home)
            engram_core._ensure_data_dir()
            conns.append(engram_core._get_db())
            states[name] = _state(conns[-1])
    finally:
        for conn in conns:
            conn.close()
        engram_core._configure_paths(saved)
    assert _counts() == {"copies": 1, "built": 1, "passed": 0}
    assert states["copy"] == states["fresh"]
    assert states["copy"]["journal_mode"] == "wal"


# -- 2: not an empty file store ---------------------------------------------------------------------

def _with_a_table(stores, tmp_path):
    conn = stores("table")
    conn.execute("CREATE TABLE mine (a)")
    conn.execute("INSERT INTO mine VALUES (1)")
    conn.commit()
    return conn


def _with_a_view_only(stores, tmp_path):
    conn = stores("view")
    conn.execute("CREATE VIEW mine AS SELECT 1 AS a")
    conn.commit()
    return conn


def _with_a_version(stores, tmp_path):
    conn = stores("version")
    conn.execute("PRAGMA user_version = 1")
    return conn


def _in_memory(stores, tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _in_a_transaction(stores, tmp_path):
    conn = stores("txn")
    conn.execute("BEGIN")
    return conn


@pytest.mark.parametrize("make", [_with_a_table, _with_a_view_only, _with_a_version, _in_memory,
                                  _in_a_transaction])
def test_2_a_store_that_is_not_empty_goes_to_the_real_function(monkeypatch, stores, tmp_path, make):
    real = engram_core._run_db_one_time_setup
    priming = []
    spy = _spy(monkeypatch, then=lambda conn, *a, **k: real(conn, *a, **k) if not priming else None)
    _setup(stores("prime"))  # a template exists, so a wrong copy would have something to copy
    priming.append("done")
    conn = make(stores, tmp_path)
    objects = [tuple(r) for r in conn.execute("SELECT name FROM sqlite_master ORDER BY name")]
    outcome = {}
    assert _setup(conn, outcome, setup_wait="server") == "SENTINEL"
    assert _setup(conn) == "SENTINEL"
    assert [(c[0], c[2]) for c in spy.calls[1:]] == [(conn, {"setup_wait": "server"}), (conn, {})]
    assert spy.calls[1][1] is outcome
    assert [tuple(r) for r in conn.execute("SELECT name FROM sqlite_master ORDER BY name")] == objects
    assert _counts() == {"copies": 0, "built": 1, "passed": 2}
    conn.close()


def test_2_an_outcome_that_already_holds_something_goes_to_the_real_function(monkeypatch, stores):
    spy = _spy(monkeypatch)
    _setup(stores("prime"), {})
    outcome = {"mine": 1}
    _setup(stores("next"), outcome)
    assert spy.calls[-1][1] is outcome and outcome["mine"] == 1
    assert _counts() == {"copies": 0, "built": 1, "passed": 1}


# -- 3: a copy is independent -----------------------------------------------------------------------

def test_3_writing_into_one_store_changes_no_other(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    built, one, two = stores("built"), stores("one"), stores("two")
    _setup(built)
    insert = "INSERT INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', 'c', '2026-01-01')"
    built.execute(insert, ("ob_built",))
    built.commit()
    _setup(one)
    assert one.execute("SELECT count(*) FROM nodes").fetchone()[0] == 0
    one.execute(insert, ("ob_one",))
    one.commit()
    _setup(two)
    assert two.execute("SELECT count(*) FROM nodes").fetchone()[0] == 0
    assert _counts() == {"copies": 2, "built": 1, "passed": 0}


# -- 4: different keys, different templates ---------------------------------------------------------

def _vector_tables(conn):
    return conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 'vec_nodes'").fetchone()[0]


@pytest.mark.parametrize("first", [False, True], ids=["no-vector-first", "vector-first"])
def test_4_vector_and_no_vector_never_share(monkeypatch, stores, first):
    cs.install(monkeypatch, engram_core, "cell")
    one, two = stores("one", vector=first), stores("two", vector=not first)
    _setup(one)
    _setup(two)
    assert (_vector_tables(one), _vector_tables(two)) == (int(first), int(not first))
    assert _counts()["built"] == 2


def test_4_the_vector_backend_flag_is_part_of_the_key(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    one, two = stores("one", vector=True), stores("two", vector=True)
    _setup(one)
    monkeypatch.setattr(engram_core, "_VEC_BACKEND_AVAILABLE", False)
    _setup(two)
    assert (_vector_tables(one), _vector_tables(two)) == (1, 0)


def test_4_hook_and_server_never_share(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    _setup(stores("server"))
    _setup(stores("hook"), setup_wait=engram_core.SETUP_WAIT_HOOK)
    assert _counts() == {"copies": 0, "built": 2, "passed": 0}


def test_4_an_outcome_asked_for_later_is_filled(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    _setup(stores("none"))
    outcome = {}
    _setup(stores("asked"), outcome)
    assert outcome == {"backup": "ok", "failed_rung": None, "error": ""}


def test_4_a_patched_schema_version_never_shares(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    _setup(stores("one"))
    monkeypatch.setattr(engram_core, "LATEST_SCHEMA_VERSION", engram_core.LATEST_SCHEMA_VERSION - 1)
    _setup(stores("two"))
    assert _counts() == {"copies": 0, "built": 2, "passed": 0}


def test_4_a_patched_real_function_never_shares(monkeypatch, stores):
    cs.install(monkeypatch, engram_core, "cell")
    _setup(stores("one"))
    monkeypatch.undo()
    monkeypatch.setattr(cs, "_templates", cs._templates)
    spy = _spy(monkeypatch)
    assert _setup(stores("two")) == "SENTINEL"
    assert len(spy.calls) == 1
    assert _setup(stores("three")) == "SENTINEL", "the copy loses the return value"
    assert len(spy.calls) == 1


@pytest.mark.parametrize("wal_first", [False, True], ids=["rollback-first", "wal-first"])
def test_4_a_copy_keeps_the_stores_own_journal_mode(monkeypatch, stores, wal_first):
    cs.install(monkeypatch, engram_core, "cell")
    modes = []
    for n, wal in enumerate((wal_first, not wal_first, wal_first, not wal_first)):
        conn = stores(f"s{n}", wal=wal)
        _setup(conn)
        modes.append(conn.execute("PRAGMA journal_mode").fetchone()[0])
        assert modes[-1] == ("wal" if wal else "delete")
    assert _counts() == {"copies": 2, "built": 2, "passed": 0}


def test_4_a_setup_that_did_not_reach_the_latest_version_is_no_template(monkeypatch, stores):
    spy = _spy(monkeypatch, then=lambda conn, *a, **k: None)  # leaves user_version at 0
    _setup(stores("one"))
    _setup(stores("two"))
    assert len(spy.calls) == 2
    assert _counts() == {"copies": 0, "built": 2, "passed": 0}


# -- 5: a failing copy raises -----------------------------------------------------------------------

def test_5_a_failing_copy_raises_and_never_builds_instead(monkeypatch, stores):
    spy = _spy(monkeypatch)
    _setup(stores("prime"))

    def broken(*args, **kwargs):
        raise RuntimeError("the copy broke")

    monkeypatch.setattr(cs, "_copy", broken)
    conn = stores("next")
    with pytest.raises(RuntimeError, match="the copy broke"):
        _setup(conn)
    assert len(spy.calls) == 1
    assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


def test_5_a_store_another_connection_is_writing_raises_and_does_not_hang(monkeypatch, stores, tmp_path):
    spy = _spy(monkeypatch)
    _setup(stores("prime"))
    monkeypatch.setattr(cs, "COPY_TIMEOUT_S", 0.3)
    conn = stores("busy")
    conn.execute("PRAGMA busy_timeout = 100")
    writer = sqlite3.connect(str(tmp_path / "busy.db"))
    try:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(cs.CopyFailed):
            _setup(conn)
    finally:
        writer.close()
    assert len(spy.calls) == 1


def test_5_a_read_only_store_raises(monkeypatch, stores, tmp_path):
    cs.install(monkeypatch, engram_core, "cell")
    _setup(stores("prime"))
    (tmp_path / "ro.db").touch()
    conn = sqlite3.connect((tmp_path / "ro.db").as_uri() + "?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            _setup(conn)
    finally:
        conn.close()


# -- 6: the real function is put back ---------------------------------------------------------------

_NESTED = textwrap.dedent('''
    import pytest
    import engram_core

    REAL = engram_core._run_db_one_time_setup

    def test_a_fails_while_opted_in(copied_store):
        assert engram_core._run_db_one_time_setup is not REAL
        assert False, "on purpose"

    def test_b_sees_the_real_one():
        assert engram_core._run_db_one_time_setup is REAL

    def test_c_patches_on_top(monkeypatch, copied_store):
        monkeypatch.setattr(engram_core, "_run_db_one_time_setup", lambda *a, **k: None)

    def test_d_sees_the_real_one():
        assert engram_core._run_db_one_time_setup is REAL
''')


def _child_env(home):
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["ENGRAM_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def test_6_the_real_function_is_back_after_a_failing_test(tmp_path):
    (tmp_path / "conftest.py").write_text(
        f"import sys\nsys.path[:0] = [{str(TESTS)!r}, {str(REPO / 'src' / 'engram')!r}]\n"
        "from _copied_store import copied_store\n")
    (tmp_path / "test_nested.py").write_text(_NESTED)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "test_nested.py", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "bt")],
        cwd=tmp_path, env=_child_env(tmp_path / "home"), capture_output=True, text=True, timeout=240)
    assert "1 failed, 3 passed" in done.stdout, done.stdout + done.stderr


# -- 7 and 8: who copies ----------------------------------------------------------------------------

def _uses_the_fixture(path: Path) -> bool:
    """True when a test file asks for `copied_store`: by `usefixtures`, `getfixturevalue` or as an
    argument. Read from the syntax tree, so a mention in a string or comment does not count."""
    source = path.read_text(encoding="utf-8")
    if "copied_store" not in source:
        return False
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            if "copied_store" in [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]:
                return True
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("usefixtures", "getfixturevalue") and any(
                    isinstance(x, ast.Constant) and x.value == "copied_store" for x in node.args):
                return True
    return False


def test_7_who_copies_is_a_closed_list():
    found = {p.name for p in TESTS.glob("test_*.py") if _uses_the_fixture(p)}
    assert found == set(cs.COPY_FILES), (
        "the test files that use `copied_store` are not the list `COPY_FILES` in tests/_copied_store.py. "
        "A new file is added on purpose, never a file that tests the set-up. "
        f"Using it but not listed: {sorted(found - set(cs.COPY_FILES))}; "
        f"listed but not using it: {sorted(set(cs.COPY_FILES) - found)}")
    assert len(cs.COPY_FILES) == len(set(cs.COPY_FILES))


def test_8_the_set_up_tests_are_not_on_the_copy_list():
    assert cs.NEVER_COPY
    assert not set(cs.NEVER_COPY) & set(cs.COPY_FILES), "a file that tests the set-up is on the copy list"
    missing = [name for name in cs.NEVER_COPY if not (TESTS / name).is_file()]
    assert not missing, f"NEVER_COPY names files that do not exist: {missing}"
    assert all(reason.strip() for reason in cs.NEVER_COPY.values())


def _run_with_tally(files):
    """A real pytest run of `files` in a child process; per file it stops once the file has shown
    that it copies (`cs.Tally`). Returns (per-file counts, completed process)."""
    work = Path(tempfile.mkdtemp(prefix="cst-"))
    try:
        out = work / "counts.json"
        code = ("import sys, pytest\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import _copied_store as cs\n"
                "sys.exit(pytest.main(sys.argv[3:], plugins=[cs.Tally(sys.argv[2])]))\n")
        args = [sys.executable, "-c", code, str(TESTS), str(out), "-q", "-p", "no:cacheprovider",
                "--basetemp", str(work / "bt")] + [f"tests/{name}" for name in files]
        done = subprocess.run(args, cwd=REPO, env=_child_env(work / "home"), capture_output=True,
                              text=True, timeout=900)
        counts = json.loads(out.read_text()) if out.exists() else {}
        return counts, done
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_8_a_run_of_a_set_up_test_copies_nothing():
    name = "test_2184_setup_diagnostics_stderr.py"
    assert name in cs.NEVER_COPY
    counts, done = _run_with_tally([name])
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert counts[name]["passed_tests"] > 0, counts
    assert counts[name]["copies"] == 0, counts


# -- 9: each listed file really copies --------------------------------------------------------------

@pytest.fixture(scope="module")
def listed_run():
    return _run_with_tally(cs.COPY_FILES)


@pytest.mark.parametrize("name", cs.COPY_FILES)
def test_9_a_listed_file_really_copies(listed_run, name):
    counts, done = listed_run
    seen = counts.get(name)
    assert seen, f"{name} did not run: " + done.stdout[-3000:] + done.stderr[-3000:]
    if not seen["passed_tests"] and seen["skipped_tests"]:
        pytest.skip(f"{name}: no test of it runs on this platform")
    assert seen["copies"] > seen["built"], (
        f"{name} is on the copy list but does not copy ({seen}): its stores are built in a child "
        "process or by another copy of engram_core. Take it off the list.")
