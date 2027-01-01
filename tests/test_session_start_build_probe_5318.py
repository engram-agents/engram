"""Contract cells for #5318 slice 3 (part of #2652): the session-start probe that says when the
running owner or the store is behind the installed tree.

Three values each session: the store's schema version (the owner's typed read when it is up; a raw
read-only open only when it is down), the tree's LATEST_SCHEMA_VERSION (read from the text of
engram_core.py, never imported) and the owner's build identity against the tree's manifest. Plus a
restart-loop signal from the owner's service unit. The healthy path prints nothing.

Every cell runs the hook in the INSTALLED (flattened) layout, as a subprocess, with
CLAUDE_PLUGIN_ROOT unset, a temporary ENGRAM_HOME and HOME, a scripted owner on a socket in that
home, and fake `systemctl` / `pgrep` first on PATH. No cell touches a real home or a real unit.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from _vec_probe_ok import pin_vec_probe_in_tree

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
HOOK_NAME = "engram-session-start-hook.py"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

LINUX = sys.platform.startswith("linux")
linux_only = pytest.mark.skipif(not LINUX, reason="the restart-count read is a systemd read")

N = 12
STAMP, COMMIT = "20261218143804", "0123abcd"
IDENT = {"build_stamp": STAMP, "build_commit": COMMIT}
OLD_IDENT = {"build_stamp": "20261101000000", "build_commit": "89abcdef"}
MAX_MANIFEST_BYTES = 1_048_576
BASELINE = "owner-restart-count.json"

W = "⚠️  ENGRAM substrate health: "
I = "ℹ️  ENGRAM substrate health: "
STALE = W + "the running owner daemon is from a different build than the installed tree; restart the owner."
UNKNOWN = I + "cannot tell which build the running owner daemon is from; restart the owner."
MANIFEST = (I + "cannot read a build identity from the installed tree's manifest, so the owner daemon "
            "cannot be compared with it; rebuild or reinstall the plugin (restarting the owner does "
            "not fix this).")
TREE_SCHEMA = (I + "cannot tell which store schema version the installed tree needs "
               "(LATEST_SCHEMA_VERSION not readable in engram_core.py).")
STORE_SCHEMA = I + "cannot tell the store's schema version."
SKIPPED = (I + "the owner and store check did not finish inside the session-start time budget; "
           "what it did not report is unknown.")


PLUGIN_STEP = ("reconnect the engram MCP server (/mcp in Claude Code), then call any engram tool "
               "(for example engram_stats)")
SOURCE_STEP = "restart server.py from this source tree, then call any engram tool"
NO_SOCKET_ACCESS = (I + "cannot tell which build the running owner daemon is from: this session cannot "
                    "open its socket ({why}); restarting the owner does not fix this.")


def behind(store: int, tree: int, step: str = PLUGIN_STEP) -> str:
    return (W + f"the store is at schema version {store} and the installed tree needs {tree}. "
            f"First migrate the store: {step}. Then restart the owner.")


def restarted(count: int, running: bool = True) -> str:
    now = "it is running now; " if running else ""
    return (I + "the owner daemon's service unit restarted since the last session start (restart count "
            f"{count}); {now}read its journal.")


def loop(count: int) -> str:
    return (W + "the owner daemon's service unit is failing or restarting in a loop (restart count "
            f"{count}); read its journal, then restart the owner.")


PROBE_MARKS = ("owner daemon", "schema version", "owner and store check", "owner daemon's service unit")


# =========================================================================================
# the installed tree, the home, the scripted owner, the fake tools
# =========================================================================================

@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The deployed layout: hooks/ flat (no hooks/claude/), runtime modules and tools/ at the root."""
    root = tmp_path_factory.mktemp("plugin") / "engram"
    (root / "hooks").mkdir(parents=True)
    for p in (SRC / "hooks" / "claude").glob("*.py"):
        shutil.copy(p, root / "hooks" / p.name)
    for p in SRC.glob("*.py"):
        shutil.copy(p, root / p.name)
    (root / "tools").mkdir()
    shutil.copy(SRC / "tools" / "engramd-owner-home-key.sh", root / "tools")
    pin_vec_probe_in_tree(root)  # #3142
    return root


class Owner:
    """A scripted owner socket. `ping` is the ping result dict; `version` the user_version result
    (None: the owner rejects the method, as an older owner does); `hang` accepts and never answers."""

    def __init__(self, home: Path, ping=None, version=N, hang=False):
        self.ping = dict(IDENT) if ping is None else ping
        self.version, self.hang = version, hang
        self.methods = []
        self.path = home / "run" / "engramd.sock"
        self._stop = threading.Event()
        self._held = []

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(self.path))
        self.srv.listen(8)
        self.srv.settimeout(0.05)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self.thread.join(timeout=2)
        for c in self._held:
            c.close()
        self.srv.close()
        self.path.unlink(missing_ok=True)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            conn.settimeout(2)
            data = b""
            try:
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                method = json.loads(data)["method"]
            except (OSError, ValueError, KeyError):
                conn.close()
                continue
            self.methods.append(method)
            if self.hang:
                self._held.append(conn)
                continue
            if method == "ping":
                reply = {"status": "ok", "result": {"contract_version": "1.6", **self.ping}}
            elif method == "user_version" and self.version is not None:
                reply = {"status": "ok", "result": {"user_version": self.version}}
            else:
                reply = {"status": "rejected", "reason": "unknown_operation", "detail": "n/a", "remedy": "n/a"}
            conn.sendall((json.dumps(reply) + "\n").encode())
            conn.close()


class Seat:
    def __init__(self, base: Path, built: Path, source: bool = False):
        self.base = base
        self.root = base / "src" / "engram" if source else base / "engram"
        shutil.copytree(built, self.root)
        self.hooks = self.root / "hooks"
        if source:  # a source checkout: hooks under hooks/claude/, and no build manifest
            (self.root / "hooks").rename(self.root / "claude-tmp")
            self.hooks.mkdir()
            (self.root / "claude-tmp").rename(self.hooks / "claude")
            self.hooks = self.hooks / "claude"
        self.home = base / "h"
        self.home.mkdir()
        self.user_home = base / "u"
        self.user_home.mkdir()
        self.bin = base / "bin"
        self.bin.mkdir()
        self.calls = base / "systemctl.calls"
        self.unit_file = base / "unit.out"
        self.imported = base / "core-imported"
        self.config()  # the defaults; a store without any config.json draws its own warning
        self.core(f"LATEST_SCHEMA_VERSION = {N}")
        self.manifest(None if source else IDENT)
        self.tool("pgrep", "echo 4242; exit 0")
        self.systemctl()
        self.unit()

    # -- the tree ---------------------------------------------------------------------------
    def core(self, line: str) -> None:
        (self.root / "engram_core.py").write_text(
            f"open({str(self.imported)!r}, 'w').close()\n# LATEST_SCHEMA_VERSION = 99\n{line}\n")

    def manifest(self, data, size: int | None = None) -> None:
        path = self.root / ".engram-build-manifest.json"
        if data is None:
            path.unlink(missing_ok=True)
            return
        text = json.dumps(data)
        if size is not None:
            text += " " * (size - len(text))
        path.write_text(text)

    # -- the fake tools ---------------------------------------------------------------------
    def tool(self, name: str, body: str) -> None:
        p = self.bin / name
        p.write_text(f"#!/bin/sh\n{body}\n")
        p.chmod(0o755)

    def systemctl(self, prefix: str = "") -> None:
        self.tool("systemctl", f'echo "$*" >> {self.calls}\n{prefix}\ncat {self.unit_file}')

    def unit(self, load="loaded", active="active", n=0) -> None:
        self.unit_file.write_text(f"NRestarts={n}\nLoadState={load}\nActiveState={active}\n")

    def owner_unit_calls(self) -> list:
        text = self.calls.read_text() if self.calls.exists() else ""
        return [ln for ln in text.splitlines() if "engramd-owner-" in ln]

    # -- the home ---------------------------------------------------------------------------
    def store(self, version: int = N, focus: int = 0) -> Path:
        db = self.home / "knowledge.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, claim TEXT, focus_reason TEXT, "
                     "focused_at TEXT, is_current INTEGER)")
        for i in range(focus):
            conn.execute("INSERT INTO nodes VALUES (?, ?, ?, '2026-10-11T08:00:00Z', 1)",
                         (f"ob_{i:04d}", "long focused claim " * 40, f"reason {i} " * 20))
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        conn.close()
        return db

    def config(self, **engramd) -> None:
        (self.home / "config.json").write_text(json.dumps({"engramd": engramd}))

    def version_of_store(self) -> int:
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    # -- one fire ---------------------------------------------------------------------------
    def run(self, source: str = "resume", stdout=subprocess.PIPE, **extra_env):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.user_home),
               "ENGRAM_HOME": str(self.home), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", **extra_env}
        began = time.monotonic()
        done = subprocess.run(
            [sys.executable, str(self.hooks / HOOK_NAME)],
            input=json.dumps({"session_id": "s-5318", "transcript_path": "", "source": source}),
            stdout=stdout, stderr=subprocess.PIPE, text=True, env=env, cwd=str(self.base), timeout=30)
        self.elapsed = time.monotonic() - began
        return done

    def fire(self, source: str = "resume", **extra_env):
        done = self.run(source, **extra_env)
        assert done.returncode == 0, done.stderr
        self.stderr = done.stderr
        return json.loads(done.stdout.strip().splitlines()[-1])["hookSpecificOutput"]["additionalContext"]


@pytest.fixture
def seat(built):
    base = Path(tempfile.mkdtemp(prefix="bp-"))  # short: the AF_UNIX path has a length limit
    try:
        yield Seat(base, built)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def source_seat(built):
    base = Path(tempfile.mkdtemp(prefix="bs-"))
    try:
        yield Seat(base, built, source=True)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def probe_lines(ctx: str) -> list:
    return [ln for ln in ctx.split("\n") if any(m in ln for m in PROBE_MARKS)]


# =========================================================================================
# refusals first
# =========================================================================================

def test_c1_an_older_owner_on_a_current_store_is_named_stale(seat):
    """Store N, tree N, owner an older build. A probe that checks only the store version says nothing."""
    seat.store(N)
    with Owner(seat.home, ping=OLD_IDENT, version=N):
        assert probe_lines(seat.fire()) == [STALE]


def test_c1b_equal_stamps_and_different_commits_are_stale(seat):
    seat.store(N)
    with Owner(seat.home, ping={**IDENT, "build_commit": "fedcba98"}):
        assert probe_lines(seat.fire()) == [STALE]


@pytest.mark.parametrize("ping", [
    {},
    {"build_stamp": "SENTINEL-" + "9" * 500, "build_commit": COMMIT},
    {"build_stamp": STAMP, "build_commit": "SENTINEL-not-hex"},
    {"build_stamp": 20261218143804, "build_commit": COMMIT},
], ids=["absent", "over-long", "malformed-commit", "wrong-type"])
def test_c2_an_owner_without_usable_identity_is_unknown_and_never_echoed(seat, ping):
    seat.store(N)
    with Owner(seat.home, ping=ping):
        ctx = seat.fire()
    assert probe_lines(ctx) == [UNKNOWN]
    assert "SENTINEL" not in ctx + seat.stderr


def test_c3_equal_builds_current_store_healthy_unit_print_nothing(seat):
    seat.store(N)
    with Owner(seat.home) as owner:
        ctx = seat.fire()
    assert "substrate health" not in ctx, ctx
    assert probe_lines(ctx) == []
    assert owner.methods == ["ping", "user_version"], owner.methods
    assert len(seat.owner_unit_calls()) == (1 if LINUX else 0), seat.owner_unit_calls()
    assert not seat.imported.exists()


def test_c4_a_store_behind_the_tree_names_both_versions_and_the_migrating_step(seat):
    """The builds match: a matching stamp waives no other check."""
    seat.store(N - 1)
    with Owner(seat.home, version=N - 1):
        assert probe_lines(seat.fire()) == [behind(N - 1, N)]


def test_c4b_a_store_ahead_of_the_tree_has_no_schema_line(seat):
    seat.store(N + 1)
    with Owner(seat.home, version=N + 1):
        assert probe_lines(seat.fire()) == []


@pytest.mark.parametrize("sock", ["absent", "stale-file"])
def test_c5_owner_down_reads_the_store_read_only(seat, sock):
    seat.store(N - 1)
    if sock == "stale-file":
        (seat.home / "run").mkdir()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(seat.home / "run" / "engramd.sock"))
        s.close()
    ctx = seat.fire()
    assert probe_lines(ctx) == [behind(N - 1, N)]
    assert seat.version_of_store() == N - 1


def test_c5b_owner_down_and_no_store_creates_none_and_says_nothing(seat):
    ctx = seat.fire()
    assert probe_lines(ctx) == []
    assert not (seat.home / "knowledge.db").exists()


def test_c5c_the_owner_is_asked_for_the_version_and_the_local_file_is_not_read(seat):
    seat.store(N)  # the file says current; the owner says behind
    with Owner(seat.home, version=N - 2):
        assert probe_lines(seat.fire()) == [behind(N - 2, N)]


def test_c5d_no_socket_and_no_owner_flag_is_silent(seat):
    seat.store(N - 1)
    seat.config(store_read_reads_via_owner=False)
    seat.unit(active="failed", n=7)
    assert probe_lines(seat.fire()) == []
    assert seat.owner_unit_calls() == []


@pytest.mark.parametrize("version", [None, True, "SENTINEL", -1, 2 ** 40], ids=[
    "older-owner", "bool", "string", "negative", "huge"])
def test_c5e_an_unusable_owner_version_is_a_named_unknown(seat, version):
    seat.store(N - 1)  # a fallback to the file would wrongly say "behind"
    with Owner(seat.home, version=version):
        ctx = seat.fire()
    assert probe_lines(ctx) == [STORE_SCHEMA]
    assert "SENTINEL" not in ctx


def test_c6_an_unreadable_tree_manifest_has_its_own_line(seat):
    seat.store(N)
    seat.manifest(None)
    with Owner(seat.home):
        assert probe_lines(seat.fire()) == [MANIFEST]


@pytest.mark.parametrize("line", [
    "", "LATEST_SCHEMA_VERSION = compute()", "LATEST_SCHEMA_VERSION = 12\nLATEST_SCHEMA_VERSION = 13",
    "    LATEST_SCHEMA_VERSION = 12",
], ids=["absent", "not-a-literal", "twice", "indented"])
def test_c7_an_unreadable_tree_version_is_a_named_unknown_never_equal(seat, line):
    seat.store(N)
    seat.core(line)
    with Owner(seat.home):
        assert probe_lines(seat.fire()) == [TREE_SCHEMA]
    assert not seat.imported.exists()


def test_c8_a_hung_owner_costs_one_call(seat):
    seat.store(N)
    with Owner(seat.home, hang=True) as owner:
        ctx = seat.fire()
    assert UNKNOWN in probe_lines(ctx) and STORE_SCHEMA in probe_lines(ctx), ctx
    assert owner.methods.count("ping") == 1 and "user_version" not in owner.methods, owner.methods
    assert seat.elapsed < 4.0, seat.elapsed


@linux_only
def test_c8b_a_spent_budget_skips_the_probe_and_says_so(seat):
    """The earlier probes use up the budget: the owner is not called, the unit is not read."""
    seat.store(N)
    seat.tool("pgrep", "exec sleep 3")
    unit_dir = seat.user_home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    (unit_dir / "engram-viz-user.service").write_text("")
    seat.systemctl('case "$*" in *is-system-running*) sleep 0.9; exit 1;; '
                   '*default.target*) sleep 0.9; exit 0;; *engram-viz*) sleep 0.9;; esac')
    with Owner(seat.home, hang=True) as owner:
        ctx = seat.fire()
    assert probe_lines(ctx) == [SKIPPED], ctx
    assert owner.methods == [], owner.methods
    assert seat.owner_unit_calls() == []


@linux_only
def test_c8c_a_hung_systemctl_is_bounded(seat):
    seat.store(N)
    seat.systemctl("exec sleep 30")
    with Owner(seat.home):
        ctx = seat.fire()
    assert seat.elapsed < 4.0, seat.elapsed
    assert probe_lines(ctx) == [], ctx


@linux_only
def test_c9_every_line_is_whole_at_the_floor_budget(seat):
    seat.store(N - 1, focus=30)
    (seat.root / "platform.json").write_text(json.dumps({"platform": "unmeasured-harness"}))
    seat.unit(active="failed", n=4)
    seat.tool("pgrep", "exit 1")  # one more health line ahead of the probe's
    with Owner(seat.home, ping=OLD_IDENT, version=N - 1):
        ctx = seat.fire(source="compact")
    assert len(ctx) <= 4000, len(ctx)
    assert " cut" in ctx.split("\n")[0] and "0 cut" not in ctx.split("\n")[0], "the fixture must overflow"
    lines = ctx.split("\n")
    for want in (STALE, behind(N - 1, N), loop(4)):
        assert want in lines, (want, ctx)


@pytest.mark.parametrize("size,want", [(MAX_MANIFEST_BYTES, []), (MAX_MANIFEST_BYTES + 1, [MANIFEST])],
                         ids=["exactly-max", "one-more"])
def test_c10_the_manifest_size_bound(seat, size, want):
    seat.store(N)
    seat.manifest(IDENT, size=size)
    with Owner(seat.home):
        assert probe_lines(seat.fire()) == want


@linux_only
@pytest.mark.parametrize("active,running", [("active", True), ("reloading", True), ("inactive", False),
                                            ("deactivating", False)])
def test_a_one_restart_and_not_failing_is_reported_without_a_remedy(seat, active, running):
    seat.store(N)
    (seat.home / BASELINE).write_text('{"nrestarts": 0}')
    seat.unit(active=active, n=1)
    with Owner(seat.home):
        lines = probe_lines(seat.fire())
    assert lines == [restarted(1, running)]
    assert "restart the owner" not in lines[0]


@linux_only
@pytest.mark.parametrize("active", ["activating", "failed"])
def test_a2_a_failing_unit_keeps_the_loop_line_with_a_stored_count(seat, active):
    seat.store(N)
    (seat.home / BASELINE).write_text('{"nrestarts": 0}')
    seat.unit(active=active, n=1)
    assert probe_lines(seat.fire()) == [loop(1)]


# -- cells for mutants that survived the first round ----------------------------------------

@linux_only
def test_b1_the_unit_read_names_exactly_this_homes_owner_unit(seat):
    seat.store(N)
    key = hashlib.sha256(os.fsencode(os.path.realpath(seat.home))).hexdigest()[:8]
    with Owner(seat.home):
        seat.fire()
    assert seat.owner_unit_calls() == [
        f"--user show -p NRestarts -p ActiveState -p LoadState engramd-owner-{key}.service"]


def test_b2_the_raw_read_connects_with_mode_ro(seat, tmp_path):
    seat.store(N - 1)
    log = tmp_path / "connects"
    spy = tmp_path / "spy"
    spy.mkdir()
    (spy / "sitecustomize.py").write_text(
        "import sqlite3\n_real = sqlite3.connect\n"
        "def connect(*a, **k):\n"
        f"    open({str(log)!r}, 'a').write(str(a[0]) + chr(10))\n"
        "    return _real(*a, **k)\n"
        "sqlite3.connect = connect\n")
    assert behind(N - 1, N) in probe_lines(seat.fire(PYTHONPATH=str(spy)))
    targets = [t for t in log.read_text().splitlines() if "knowledge.db" in t]
    assert targets and all(t.startswith("file:") and t.endswith("?mode=ro") for t in targets), targets


def test_b3_a_file_that_is_not_sqlite_is_a_named_unknown(seat):
    (seat.home / "knowledge.db").write_bytes(b"this is not a database " * 200)
    assert probe_lines(seat.fire()) == [STORE_SCHEMA]


@linux_only
def test_b4_a_fire_that_dies_before_its_output_keeps_the_old_count(seat):
    seat.store(N)
    (seat.home / BASELINE).write_text('{"nrestarts": 2}')
    seat.unit(n=3)
    with Owner(seat.home), open("/dev/full", "w") as full:
        done = seat.run(stdout=full)
    assert done.returncode != 0, done.stderr
    assert len(seat.owner_unit_calls()) == 1, "the probe must have read the unit"
    assert _baseline(seat) == 2


@linux_only
def test_b5_a_nearly_spent_deadline_bounds_every_timeout(seat, monkeypatch):
    import subprocess as sp_module
    hooks = str(SRC / "hooks" / "claude")
    monkeypatch.syspath_prepend(hooks)
    import _session_probe as probe
    seen = []

    class Client:
        class Ok:
            def __init__(self, result):
                self.result = result

        class Unavailable:
            reason = "down"

        def read(self, method, params, *, timeout, socket_path):
            seen.append((method, timeout))
            return self.Ok(dict(IDENT) if method == "ping" else {"user_version": N})

    def run(argv, **kwargs):
        seen.append((argv[0], kwargs["timeout"]))
        return sp_module.CompletedProcess(argv, 0, "0123abcd\n" if argv[0] == "bash"
                                          else "NRestarts=0\nLoadState=loaded\nActiveState=active\n", "")

    monkeypatch.setattr(sp_module, "run", run)
    (seat.home / "run").mkdir()
    (seat.home / "run" / "engramd.sock").write_text("")
    probe.probe(str(seat.home), deadline=100.05, mono=lambda: 100.0, load_client=lambda: Client(),
                any_owner_flag_on=True)
    assert [m for m, _ in seen] == ["ping", "user_version", "bash", "systemctl"], seen
    assert all(0 < t <= 0.0501 for _, t in seen), seen


def test_b6_a_failing_flag_helper_does_not_start_a_probe(seat):
    seat.store(N - 1)
    (seat.root / "engramd_owner_flags.py").write_text("raise RuntimeError('broken helper')\n")
    seat.unit(active="failed", n=3)
    assert probe_lines(seat.fire()) == []
    assert seat.owner_unit_calls() == []


# -- source checkout, empty shell, migrate step, unreachable socket ---------------------------

@pytest.mark.parametrize("ping", [dict(IDENT), {}], ids=["identity", "no-identity"])
def test_c_a_source_checkout_without_a_manifest_says_nothing_about_identity(source_seat, ping):
    source_seat.store(N)
    with Owner(source_seat.home, ping=ping) as owner:
        ctx = source_seat.fire()
    assert probe_lines(ctx) == [], ctx
    assert "ping" in owner.methods


def test_c_and_a_hung_owner_in_a_source_checkout_has_no_identity_line(source_seat):
    source_seat.store(N)
    with Owner(source_seat.home, hang=True):
        assert probe_lines(source_seat.fire()) == [STORE_SCHEMA]


def test_e_the_behind_line_of_a_source_tree_names_its_own_step(source_seat):
    source_seat.store(N - 1)
    assert probe_lines(source_seat.fire()) == [behind(N - 1, N, SOURCE_STEP)]


def test_e2_the_step_is_the_remedy_modules_own_text(seat):
    """Not a restatement: change the module's text and the line follows."""
    remedy = seat.root / "engramd_remedy.py"
    text = remedy.read_text()
    assert "(for example engram_stats)" in text
    remedy.write_text(text.replace("(for example engram_stats)", "(marker-xyz)"))
    seat.store(N - 1)
    assert "(marker-xyz). Then restart the owner." in probe_lines(seat.fire())[0]


def test_d_an_empty_shell_is_no_store(seat):
    conn = sqlite3.connect(str(seat.home / "knowledge.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    assert probe_lines(seat.fire()) == []


def test_d3_version_zero_and_an_empty_table_list_is_a_named_unknown(seat):
    """SQLite 3.37+ always lists main.sqlite_schema, so a real store cannot produce no rows: the
    probe's connection is stubbed. The real store is current, so a read that missed the stub is
    silent and fails here too."""
    seat.store(N)
    executed = seat.home / "executed-sql"
    probe = seat.hooks / "_session_probe.py"
    probe.write_text(probe.read_text() + f"""

class _NoTables:
    def execute(self, sql):
        with open({str(executed)!r}, "a") as log:
            log.write(sql + chr(10))
        self.rows = [(0,)] if sql == "PRAGMA user_version" else []
        return self

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def connect_regular_ro(*args, **kwargs):
    return _NoTables()
""")
    assert probe_lines(seat.fire()) == [STORE_SCHEMA]
    # The line alone is not enough: the probe's catch-all prints it for any failure in the read.
    assert "PRAGMA table_list" in executed.read_text().splitlines()


def test_d2_version_zero_with_tables_is_behind(seat):
    seat.store(0)
    assert probe_lines(seat.fire()) == [behind(0, N)]


@pytest.mark.parametrize("reason,why", [("permission", "permission denied"), ("local", "local socket error")])
def test_f_a_socket_this_session_cannot_open_gets_no_restart_advice(seat, reason, why):
    client = seat.root / "engramd_client.py"
    client.write_text(client.read_text() + f"""

def read(method, params, *, timeout=2.0, socket_path=None):
    return _unavailable(socket_path=str(socket_path), bound=timeout, detail="x", request_id=None, reason={reason!r})
""")
    seat.store(N - 1)
    (seat.home / "run").mkdir()
    (seat.home / "run" / "engramd.sock").write_text("")
    lines = probe_lines(seat.fire())
    assert lines == [NO_SOCKET_ACCESS.format(why=why), STORE_SCHEMA]
    assert not any("restart the owner." in ln for ln in lines)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root searches any directory")
def test_an_unsearchable_socket_directory_is_not_an_absent_owner(seat):
    """A listening owner behind a `run/` this user cannot search: `exists` says False there, and
    the store must not be opened as if nobody were listening."""
    seat.store(N - 1)
    with Owner(seat.home):
        (seat.home / "run").chmod(0)
        try:
            lines = probe_lines(seat.fire())
        finally:
            (seat.home / "run").chmod(0o700)
    assert lines == [NO_SOCKET_ACCESS.format(why="permission denied"), STORE_SCHEMA]


def test_h_the_restart_count_file_is_kept_out_of_the_backup():
    import engram_core
    assert BASELINE in engram_core.ENGRAM_GITIGNORE_PATTERNS


def test_pins_against_the_real_tree():
    """The probe copies three facts to avoid imports; each is pinned to its owner."""
    import engram_build_identity
    import engram_core
    import engramd_client
    hooks = str(SRC / "hooks" / "claude")
    sys.path.insert(0, hooks)
    try:
        import _session_probe as probe
    finally:
        sys.path.remove(hooks)
    assert probe.tree_dir() == SRC.resolve()
    assert probe.tree_schema_version(SRC) == engram_core.LATEST_SCHEMA_VERSION
    assert probe.OWNER_UNKNOWN_LINE.endswith(engram_build_identity.UNKNOWN_LINE.removeprefix("ENGRAM: "))
    home = Path("/x/h")
    assert engramd_client.socket_path_for_home(home) == home / "run" / "engramd.sock"


# =========================================================================================
# the restart-loop signal
# =========================================================================================

def _baseline(seat):
    path = seat.home / BASELINE
    return json.loads(path.read_text())["nrestarts"] if path.exists() else None


@linux_only
def test_c11_the_loop_line_needs_a_stored_count_to_compare(seat):
    seat.store(N)
    with Owner(seat.home):
        seat.unit(n=2)
        assert probe_lines(seat.fire()) == []  # no baseline: unknown, not zero
        assert _baseline(seat) == 2
        assert probe_lines(seat.fire()) == []  # unchanged
        seat.unit(n=3)
        assert probe_lines(seat.fire()) == [restarted(3)]
        assert _baseline(seat) == 3
        seat.unit(n=0)  # a reboot resets the counter
        assert probe_lines(seat.fire()) == []
        assert _baseline(seat) == 0


@linux_only
@pytest.mark.parametrize("active", ["activating", "failed"])
def test_c11b_a_failing_unit_is_named_without_a_stored_count(seat, active):
    seat.store(N)
    seat.unit(active=active, n=5)
    assert probe_lines(seat.fire()) == [loop(5)]


@linux_only
@pytest.mark.parametrize("load", ["not-found", "masked", "error", ""])
def test_c12_a_unit_that_is_not_loaded_is_unknown_and_stores_nothing(seat, load):
    seat.store(N)
    seat.unit(load=load, active="failed", n=0)
    assert probe_lines(seat.fire()) == []
    assert len(seat.owner_unit_calls()) == 1, seat.owner_unit_calls()
    assert not (seat.home / BASELINE).exists()


@linux_only
def test_c12b_a_failing_systemctl_is_silent_and_stores_nothing(seat):
    seat.store(N)
    seat.systemctl("exit 1")
    assert probe_lines(seat.fire()) == []
    assert not (seat.home / BASELINE).exists()


@linux_only
@pytest.mark.parametrize("content", ["not json", '{"nrestarts": true}', '{"nrestarts": "0"}', "[0]"])
def test_c12c_a_corrupt_stored_count_is_no_baseline(seat, content):
    seat.store(N)
    (seat.home / BASELINE).write_text(content)
    seat.unit(n=9)
    assert probe_lines(seat.fire()) == []
    assert _baseline(seat) == 9


@linux_only
def test_the_upgrade_flow_tool_reads_the_restart_count_through_the_probe(tmp_path):
    """tools/upgrade_flow.py calls the probe's `_Fire` and `_unit_state`; renaming either would make it
    record "unknown" without an error. It lives here because this file is what a probe change selects."""
    home, fakes = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    fakes.mkdir()
    fake = fakes / "systemctl"
    fake.write_text("#!/bin/sh\nprintf 'NRestarts=7\\nActiveState=active\\nLoadState=loaded\\n'\n")
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    env.update(HOME=str(tmp_path), ENGRAM_HOME=str(home), PYTHONDONTWRITEBYTECODE="1",
               PATH=str(fakes) + os.pathsep + env.get("PATH", ""))
    done = subprocess.run([sys.executable, str(SRC / "tools" / "upgrade_flow.py"), "open-log"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    (log,) = (home / "upgrade-logs").iterdir()
    assert json.loads(log.read_text())["nrestarts"] == 7
