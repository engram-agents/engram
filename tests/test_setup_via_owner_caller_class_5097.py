"""Contract cells for #5097 (part of #2652 S-2): a hook process keeps its caller class for every tool call, and a
hung owner is not pinged on every call. Written BEFORE the implementation (contract-first, #3045).

Defect A. `EngramClient(setup_wait="hook")` decided as a hook in its constructor, but every later tool call used
`_get_db()` = the SERVER class, so a hook process sent one write-class `ensure_setup` on its first tool call.
Contract A: a client built with a caller class makes it the process default (`engram_core._PROCESS_SETUP_WAIT`,
set by `_set_process_setup_wait`); `_get_db(setup_wait=None)` resolves explicit argument > process default >
`SETUP_WAIT_SERVER`.

Defect B. Routes that do not mark the path ("current" after a failing owner; the hook "skip") decide again on every
`_get_db`, and the ping waits `per_call` (10 s) whatever the caller. Contract B: an in-process negative cache (per
resolved DB path, `SETUP_OWNER_FAILING_CACHE_S`) for the FAILING classification, which still runs the read-only
version probe every time; and a short ping bound for the hook class (`SETUP_OWNER_HOOK_PING_S`), asserted against
the smallest `timeout` in `hooks/hooks.json`.

Fixtures are imported from the PR2 file, not copied.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_core  # noqa: E402
from tools import _owner_read  # noqa: E402

from test_owner_setup_via_owner_s2_pr2 import (  # noqa: E402,F401  (home is a fixture, used by name)
    _Trace,
    _answer,
    _core,
    _count_ensure_setup_calls,
    _failing_write,
    _fake_client,
    _real_store_at,
    _server_ready,
    _start_owner,
    _user_version,
    _write_config,
    home,
)

pytestmark = pytest.mark.owner_schema_gate_real

HOOKS_JSON = REPO_ROOT / "src" / "engram" / "hooks" / "hooks.json"
_STATS = {"sections": ["confidence", "memory"]}


# --- Defect A ----------------------------------------------------------------------------------------------------

def _client(home: Path, monkeypatch, **kw):
    from engram_client import EngramClient
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    return EngramClient(db_dir=str(home), **kw)


@requires_linux_owner
def test_a1_a_hook_client_asks_ensure_setup_on_no_tool_call(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    try:
        client = _client(home, monkeypatch, setup_wait="hook")
        assert calls == [], "the constructor already asked"
        stats = client.call("engram_stats", _STATS)
        surface = client.call("engram_surface", {"query": "worth protecting"})
        # control: both calls reached the store (an error dict here would make 0 asks meaningless)
        assert "error" not in stats and "error" not in surface, (stats, surface)
        assert calls == [], f"a hook-class process asked ensure_setup {len(calls)} time(s) on its tool calls"
    finally:
        owner.stop()


@requires_linux_owner
def test_a2_an_explicit_argument_wins_over_the_process_default(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    try:
        client = _client(home, monkeypatch, setup_wait="hook")
        core = client._server.core
        # the process default is what makes the explicit-wins cell mean something (without it this asks once anyway)
        assert core._PROCESS_SETUP_WAIT == core.SETUP_WAIT_HOOK
        assert calls == []
        core._get_db(setup_wait=core.SETUP_WAIT_SERVER).close()
        assert len(calls) == 1, calls
    finally:
        owner.stop()


@requires_linux_owner
def test_a3_a_process_that_never_builds_a_client_behaves_as_today(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    core = _server_ready(home, monkeypatch)
    try:
        assert core._PROCESS_SETUP_WAIT is None
        core._get_db(setup_wait=core.SETUP_WAIT_HOOK).close()      # cell 6's result
        assert calls == []
        core._get_db().close()                                      # cell 5's result: the server class asks once
        core._get_db().close()
        assert len(calls) == 1, calls
    finally:
        owner.stop()


@requires_linux_owner
def test_a4_a_client_without_a_caller_class_leaves_the_default_unset(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    try:
        client = _client(home, monkeypatch)
        assert client._server.core._PROCESS_SETUP_WAIT is None
        assert calls == []
        client.call("engram_stats", _STATS)
        assert len(calls) == 1, calls
    finally:
        owner.stop()


def test_a5_a_class_the_setup_lock_does_not_know_is_refused_and_leaves_the_default_alone(home):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    core = _core()
    assert core._PROCESS_SETUP_WAIT is None
    for bad in ("bogus", "", "HOOK", None, 3):
        with pytest.raises(ValueError):
            core._set_process_setup_wait(bad)
        assert core._PROCESS_SETUP_WAIT is None, bad
    core._set_process_setup_wait(core.SETUP_WAIT_HOOK)
    assert core._PROCESS_SETUP_WAIT == core.SETUP_WAIT_HOOK
    with pytest.raises(ValueError):
        core._set_process_setup_wait("bogus")
    assert core._PROCESS_SETUP_WAIT == core.SETUP_WAIT_HOOK        # unchanged, not reset
    for ok in (core.SETUP_WAIT_SERVER, core.SETUP_WAIT_OWNER, core.SETUP_WAIT_HOOK):
        core._set_process_setup_wait(ok)
        assert core._PROCESS_SETUP_WAIT == ok


def test_a6_flag_off_a_hook_client_runs_todays_setup_once_in_the_constructor_and_never_asks(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=None)
    asked = []
    monkeypatch.setattr(_owner_read, "write", lambda *a, **k: asked.append(a))
    trace = _Trace(monkeypatch)
    client = _client(home, monkeypatch, setup_wait="hook")
    # the store's own final bump; another database's own `user_version = 1` write is not this store's setup
    bump = f"PRAGMA user_version = {latest}"
    bumps = [s for s in trace.statements if s.strip() == bump]
    assert bumps, "today's setup did not run in the constructor"
    assert _user_version(home / "knowledge.db") == latest
    client.call("engram_stats", _STATS)
    after = [s for s in trace.statements if s.strip() == bump]
    assert len(after) == len(bumps), "the tool call ran the setup again"
    assert asked == []


# --- Defect B ----------------------------------------------------------------------------------------------------

class _Pings:
    """A fake engramd client that counts pings and records each ping's timeout."""

    def __init__(self, monkeypatch, answer):
        self.timeouts: list = []
        client = _fake_client(lambda ns: answer(ns))
        inner = client.read

        def read(method, params, **kw):
            if method == "ping":
                self.timeouts.append(kw.get("timeout"))
            return inner(method, params, **kw)
        client.read = read
        monkeypatch.setattr(_owner_read, "import_runtime", lambda module: client)

    @property
    def count(self):
        return len(self.timeouts)


def _flag_on_core(home, monkeypatch, *, version=None):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION if version is None else version)
    _write_config(home, flag=True)
    core = _server_ready(home, monkeypatch)
    return core


def test_b1_a_failing_ping_is_not_repeated_inside_the_window(home, monkeypatch):
    core = _flag_on_core(home, monkeypatch)
    pings = _Pings(monkeypatch, lambda ns: ns.Unavailable("timeout"))
    core._get_db().close()
    core._get_db().close()
    assert pings.count == 1, pings.timeouts
    assert str((home / "knowledge.db").resolve()) not in core._db_setup_done_paths


def test_b2_the_failing_ping_is_repeated_once_the_window_has_passed(home, monkeypatch):
    core = _flag_on_core(home, monkeypatch)
    monkeypatch.setattr(core, "SETUP_OWNER_FAILING_CACHE_S", 0.2)
    pings = _Pings(monkeypatch, lambda ns: ns.Unavailable("timeout"))
    core._get_db().close()
    core._get_db().close()
    assert pings.count == 1, pings.timeouts       # inside the window: cached (without this a dropped cache passes)
    time.sleep(0.4)
    core._get_db().close()
    assert pings.count == 2, pings.timeouts       # past it: the owner is asked again


def test_b3_inside_the_window_a_store_below_latest_still_raises_every_time(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    core = _flag_on_core(home, monkeypatch, version=latest - 1)
    pings = _Pings(monkeypatch, lambda ns: ns.Unavailable("timeout"))
    for _ in range(3):
        with pytest.raises(core.OwnerSetupRefused):
            core._get_db()
    assert pings.count == 1, pings.timeouts
    assert _user_version(home / "knowledge.db") == latest - 1


def _ok(ns):
    return ns.Ok()


@pytest.mark.parametrize("name,ping,write,wait,expect", [
    ("down, direct route", lambda ns: ns.Unavailable("down"), None, "server", "direct"),
    ("live and answered, path marked", _ok, lambda *a, **k: _answer(), "server", "answered"),
    ("hook skip", _ok, None, "hook", "skip"),
    ("failed answer, refusal", _ok, lambda *a, **k: _answer(state="failed", error="boom"), "server", "refused"),
])
def test_b4_no_entry_is_recorded_for_down_answered_skip_or_failed(home, monkeypatch, name, ping, write, wait, expect):
    core = _flag_on_core(home, monkeypatch)
    _Pings(monkeypatch, ping)
    if write is not None:
        monkeypatch.setattr(_owner_read, "write", write)
    caller = core.SETUP_WAIT_HOOK if wait == "hook" else core.SETUP_WAIT_SERVER
    if expect == "refused":
        with pytest.raises(core.OwnerSetupRefused):
            core._decide_setup_beside_owner(caller)
    else:
        assert core._decide_setup_beside_owner(caller)[0] == expect
    assert not core._setup_owner_failing_until, core._setup_owner_failing_until


@pytest.mark.parametrize("reason", ["timeout", "busy"])
def test_b5_an_ask_that_fails_after_a_live_ping_is_cached_like_a_failing_ping(home, monkeypatch, reason):
    core = _flag_on_core(home, monkeypatch)
    pings = _Pings(monkeypatch, _ok)
    asked = []

    def write(spec, method, params, request_id=None):
        asked.append(method)
        return _failing_write(reason, "none")(spec, method, params, request_id)
    monkeypatch.setattr(_owner_read, "write", write)
    core._get_db().close()
    core._get_db().close()
    assert pings.count == 1, pings.timeouts
    assert asked == ["ensure_setup"], asked


def test_b6_the_hook_class_pings_with_the_short_bound_and_every_other_class_with_per_call(home, monkeypatch):
    core = _flag_on_core(home, monkeypatch)
    per_call = core._setup_owner_spec().per_call
    monkeypatch.setattr(_owner_read, "write", lambda *a, **k: _answer())
    for wait, expected in ((core.SETUP_WAIT_HOOK, core.SETUP_OWNER_HOOK_PING_S),
                           (core.SETUP_WAIT_SERVER, per_call),
                           (core.SETUP_WAIT_OWNER, per_call)):
        pings = _Pings(monkeypatch, _ok)
        core._decide_setup_beside_owner(wait)
        assert pings.timeouts == [expected], (wait, pings.timeouts, expected)
    assert core.SETUP_OWNER_HOOK_PING_S != per_call            # the cell cannot pass with one number for both


def _hook_timeouts(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "timeout" and isinstance(value, (int, float)) and not isinstance(value, bool):
                yield value
            else:
                yield from _hook_timeouts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _hook_timeouts(item)


def test_b7_the_hook_ping_bound_is_below_the_smallest_hook_budget():
    timeouts = list(_hook_timeouts(json.loads(HOOKS_JSON.read_text())))
    assert timeouts, "no hook timeout found in hooks.json: the cell would pass on nothing"
    smallest = min(timeouts)
    bound = engram_core.SETUP_OWNER_HOOK_PING_S
    assert bound < smallest, (
        f"SETUP_OWNER_HOOK_PING_S={bound} s is not below the smallest hook timeout in hooks.json ({smallest} s): "
        f"a hook would be killed by the harness before its ping returns"
    )


def test_b8_a_failing_entry_for_one_store_does_not_silence_another(home, monkeypatch):
    """Contract: a failing decision recorded for store A suppresses pings ONLY for store A.

    Inside A's window, a `_get_db()` for a different store B in the same process still pings B's owner
    (and records B's own entry); A stays suppressed. The cell causes a REAL failing decision on A, then moves
    the SAME module to B: a constant cache key would make B read A's live entry and skip its ping."""
    latest = engram_core.LATEST_SCHEMA_VERSION
    other = Path(tempfile.mkdtemp(prefix="s2b-"))     # short path, like the `home` fixture
    try:
        # each _real_store_at builds a fresh engram_core module and the cache dict lives on it, so the
        # module the cell uses must be the LAST one built: B first, A last
        _real_store_at(other, latest)
        _write_config(other, flag=True)
        _real_store_at(home, latest)
        _write_config(home, flag=True)
        core = _server_ready(home, monkeypatch)
        key_a = str((home / "knowledge.db").resolve())
        key_b = str((other / "knowledge.db").resolve())
        assert key_a != key_b
        pings = _Pings(monkeypatch, lambda ns: ns.Unavailable("timeout"))

        core._get_db().close()
        assert pings.count == 1, pings.timeouts                  # A failed for real: its entry is recorded
        assert key_a in core._setup_owner_failing_until

        core._configure_paths(str(other))
        core._db_setup_done_paths.clear()
        core._get_db().close()
        assert pings.count == 2, pings.timeouts                  # B is pinged although A's entry is live
        assert key_b in core._setup_owner_failing_until

        core._configure_paths(str(home))
        core._get_db().close()
        assert pings.count == 2, pings.timeouts                  # A is still inside its own window
        assert key_a in core._setup_owner_failing_until and key_b in core._setup_owner_failing_until
    finally:
        os.chmod(other, 0o700)
        shutil.rmtree(other, ignore_errors=True)


def test_b9_the_failing_key_is_the_resolved_path_so_a_symlink_to_the_same_store_shares_the_entry(home, monkeypatch):
    """Contract (#5233): the negative cache is keyed by the RESOLVED db path. The same store reached through a
    symlink does not ping again inside the window; a different store does (control)."""
    latest = engram_core.LATEST_SCHEMA_VERSION
    other = Path(tempfile.mkdtemp(prefix="s2c-"))
    link_dir = Path(tempfile.mkdtemp(prefix="s2l-"))
    try:
        _real_store_at(other, latest)
        _write_config(other, flag=True)
        _real_store_at(home, latest)
        _write_config(home, flag=True)
        core = _server_ready(home, monkeypatch)
        link = link_dir / "via-link"
        link.symlink_to(home, target_is_directory=True)
        key = str((home / "knowledge.db").resolve())
        pings = _Pings(monkeypatch, lambda ns: ns.Unavailable("timeout"))

        core._get_db().close()                                   # S through its real absolute path
        assert pings.count == 1, pings.timeouts
        assert list(core._setup_owner_failing_until) == [key]

        core._configure_paths(str(link))                         # the SAME store through a symlink
        core._db_setup_done_paths.clear()
        core._get_db().close()
        assert pings.count == 1, pings.timeouts                  # no new ping: same resolved key
        assert list(core._setup_owner_failing_until) == [key]    # one entry, keyed by the resolved path

        core._configure_paths(str(other))                        # control: a DIFFERENT store does ping
        core._db_setup_done_paths.clear()
        core._get_db().close()
        assert pings.count == 2, pings.timeouts
        assert len(core._setup_owner_failing_until) == 2
    finally:
        os.chmod(other, 0o700)
        shutil.rmtree(other, ignore_errors=True)
        shutil.rmtree(link_dir, ignore_errors=True)
