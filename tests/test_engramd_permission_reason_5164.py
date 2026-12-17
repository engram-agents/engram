"""#5164 item 2 -- a pre-connect PermissionError is its own Unavailable reason, `permission`, not `down`.

Why: `down` tells an owner-read caller "nothing is listening, a direct `mode=ro` open is safe". A socket this
caller cannot reach (EACCES / EPERM on the socket file or a parent directory) says nothing of the kind: an owner
may be live and serving. Read as `down`, a permission-broken socket silently fell back to the direct open that the
owner flags exist to remove, and the sites that read `down` as "nothing reached the owner" printed the wrong
sentence ("start the owner", "may or may not have committed").

Contract (each cell written before the change, and run on the base commit):

  K1  the client: a PermissionError (EACCES or EPERM) raised BEFORE connect() returned is
      Unavailable(reason="permission"); with a REAL socket file the caller cannot reach it is too.
      Controls: ENOENT, ENOTSOCK and ConnectionRefused still give `down`; a PermissionError AFTER connect() is
      still `protocol`.
  K1b `permission` is in UNAVAILABLE_REASONS and its remedy says restarting the owner will not help
  Class A (`down` means "safe to open the store directly": permission must NOT be treated like it)
  A1  store_read decides `refused`, never `direct-ro`
  A2  install_selfcheck reports `refused`, never `direct`
  A3  engram_core._ask_owner_for_store_class declines, opens nothing, and never says `damaged`
  Class B (`down` means "nothing reached the owner": permission joins it with its OWN message and remedy)
  B1  _owner_read.snapshot: nothing was sent / archived (not INDETERMINATE), tagged `permission`, owner_down NOT set
  B2  _owner_read.write: the request was not sent and nothing was written (not "may or may not have committed")
  B3  _owner_read.failure(): the permission remedy, never "start the owner"
  B4  fts_integrity_check._ping / main: its own state and skip line, not `inconclusive`, the SKIP exit code
  B5  engram_core._classify_owner_for_setup: not `down`, its own state `permission`
  B6  engram_core._decide_setup_beside_owner: permission takes the SAFE route (never `direct`), and says this
      process cannot reach the owner's socket, never "the engramd owner is up"
  B8  the owner serving probe (hooks/claude/_engramd_owner_hook_io.serving): a `permission` ping is `ambiguous:` AT
      ONCE (no polling), like `path_too_long`; `down` still polls and says `notserving:` with `(last: down)`
  B7  the write-path check after `ensure_setup` (owner_reason == "permission") takes the same safe route
"""

from __future__ import annotations

import argparse
import errno
import importlib.util
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import engram_core  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_owner_flags as flags  # noqa: E402

from tools import _owner_read as owner_read  # noqa: E402
from tools import fts_integrity_check as fts  # noqa: E402

# Shared helpers of the neighbouring #4868 / #5098 cells (the same instruments: a direct-open audit hook, a scripted client).
from test_config_missing_via_owner_5098 import (  # noqa: E402
    DAMAGED_PHRASE, DECLINED, DIRECT_NOTE, KEY as CM_KEY, OwnerScript, Opens, no_nodes_table, refuse,
)
from test_owner_path_too_long_4868 import (  # noqa: E402
    ISC_FLAG, SEED_NODES, SR_FLAG, STORE_READ, SELFCHECK, _isc_store, _load, _OPENS, _set_flag, _sr_lines,
    _sr_store, _WATCH,
)
from test_owner_serving_probe_3736 import (  # noqa: E402
    _FakeRejected, _FakeUnavailable, _probe_budget, _run_serving_with_script,
)
from test_store_read_2652_unit02 import _unavailable  # noqa: E402

RESTART_STEP_PREFIX = "Check whether the engramd process is running and (re)start it"
NOT_HELP = "restarting the owner will not help"


def _mkdtemp(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp")).resolve()


def _un(reason):
    return ec.Unavailable(socket_path="x", bound=1.0, agent_steps=["a"], human_steps=["h"], detail="d", reason=reason)


# ------------------------------------------------------------------------------------------ K1: the client

class _Sock:
    """A stand-in AF_UNIX socket: connect() and (optionally) sendall() raise what the cell says."""

    connect_exc = None
    sendall_exc = None

    def __init__(self, *a, **k):
        pass

    def settimeout(self, value):
        pass

    def connect(self, path):
        if type(self).connect_exc is not None:
            raise type(self).connect_exc

    def sendall(self, data):
        if type(self).sendall_exc is not None:
            raise type(self).sendall_exc

    def recv(self, n):
        return b""

    def close(self):
        pass


def _sock_class(connect_exc=None, sendall_exc=None):
    return type("_S", (_Sock,), {"connect_exc": connect_exc, "sendall_exc": sendall_exc})


def _call(monkeypatch, sock_cls, tmp_path, method="read"):
    monkeypatch.setattr(ec.socket, "socket", sock_cls)
    monkeypatch.setattr(ec, "platform_arm", lambda: "linux")  # a refused connect on darwin reads the pidfile
    sp = Path("/tmp/perm5164-fake.sock")  # short: pytest's tmp_path is over the AF_UNIX limit on macOS; never created
    if method == "read":
        return ec.read("ping", {}, timeout=1.0, socket_path=sp)
    return ec.write("noop", {}, timeout=1.0, socket_path=sp)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM], ids=["EACCES", "EPERM"])
@pytest.mark.parametrize("method", ["read", "write"])
def test_k1_a_pre_connect_permission_error_is_permission(monkeypatch, tmp_path, code, method):
    exc = PermissionError(code, os.strerror(code))
    res = _call(monkeypatch, _sock_class(connect_exc=exc), tmp_path, method)
    assert isinstance(res, ec.Unavailable), res
    assert res.reason == "permission", res
    assert res.owner_pid is None
    steps = list(res.agent_steps) + list(res.human_steps)
    assert not any(s.startswith(RESTART_STEP_PREFIX) for s in steps), steps


@pytest.mark.parametrize("exc", [
    pytest.param(FileNotFoundError(errno.ENOENT, "No such file"), id="ENOENT"),
    pytest.param(OSError(errno.ENOTSOCK, "Socket operation on non-socket"), id="ENOTSOCK"),
    pytest.param(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), id="refused"),
])
def test_k1_control_the_down_errnos_are_still_down(monkeypatch, tmp_path, exc):
    res = _call(monkeypatch, _sock_class(connect_exc=exc), tmp_path)
    assert isinstance(res, ec.Unavailable) and res.reason == "down", res


def test_k1_control_a_permission_error_after_connect_is_still_protocol(monkeypatch, tmp_path):
    exc = PermissionError(errno.EPERM, os.strerror(errno.EPERM))
    res = _call(monkeypatch, _sock_class(sendall_exc=exc), tmp_path)
    assert isinstance(res, ec.Unavailable) and res.reason == "protocol", res


@pytest.mark.skipif(os.geteuid() == 0, reason="root passes every permission check: connect() would not get EACCES")
@pytest.mark.parametrize("how", ["socket-file-mode", "directory-mode"])
def test_k1_a_real_socket_the_caller_cannot_reach_is_permission(how):
    d = _mkdtemp("perm5164-")
    sub = d / "d"
    sub.mkdir()
    sp = sub / "e.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sp))
        srv.listen(1)
        target, mode = (sp, 0o000) if how == "socket-file-mode" else (sub, 0o000)
        os.chmod(target, mode)
        res = ec.read("ping", {}, timeout=1.0, socket_path=sp)
    finally:
        os.chmod(sub, 0o700)
        srv.close()
        shutil.rmtree(d, ignore_errors=True)
    assert isinstance(res, ec.Unavailable), res
    assert res.reason == "permission", res
    assert "ermission" in res.detail, res.detail


def test_k1_control_the_same_real_socket_with_its_modes_intact_answers_a_connect():
    """The real-socket cell's own control: reachable modes get past connect (the owner here never answers, so the
    reason is not `permission` and not `down`)."""
    d = _mkdtemp("perm5164-")
    sp = d / "e.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sp))
        srv.listen(1)
        res = ec.read("ping", {}, timeout=0.3, socket_path=sp)
    finally:
        srv.close()
        shutil.rmtree(d, ignore_errors=True)
    assert isinstance(res, ec.Unavailable) and res.reason in ("timeout", "protocol"), res


def test_k1b_permission_is_a_reason_with_its_own_remedy_row():
    assert "permission" in ec.UNAVAILABLE_REASONS
    assert "permission" in ec._REMEDY_STEPS
    assert ec._REMEDY_STEPS["permission"] != ec._REMEDY_STEPS["down"]
    agent, human = ec._REMEDY_STEPS["permission"]
    assert agent and human
    assert NOT_HELP in " ".join(agent + human).lower()
    # the agent steps and the human steps each carry the message on their own (a joined check passes if one half does)
    for who, steps in (("agent", agent), ("human", human)):
        text = " ".join(steps).lower()
        assert NOT_HELP in text, (who, steps)
        # drop the two negated phrasings, then no step may tell the reader to restart / start / (re)start the owner
        residue = text.replace(NOT_HELP, "").replace("do not restart the owner", "")
        for verb in ("restart", "(re)start", "start "):
            assert verb not in residue, (who, verb, steps)


# ------------------------------------------------------------------------------------------ A1: store_read

def _run_store_read(home, argv, capsys, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    mod = _load(STORE_READ, "store_read_5164")
    del _OPENS[:]
    _WATCH["store"] = os.path.realpath(str(home / "knowledge.db"))
    _WATCH["thread"] = threading.get_ident()
    capsys.readouterr()
    try:
        try:
            rc = mod.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
    finally:
        _WATCH["store"] = None
    out = capsys.readouterr()
    return (0 if rc is None else rc), out.out, out.err, list(_OPENS)


def test_a1_store_read_refuses_on_a_permission_ping_and_never_opens_the_store(capsys, monkeypatch):
    home = _mkdtemp("perm5164-sr-")
    try:
        _sr_store(home)
        _set_flag(home, SR_FLAG)
        monkeypatch.setattr(ec, "read", lambda *a, **k: _un("permission"))
        rc, out, err, opens = _run_store_read(home, ["ids", "--since", ""], capsys, monkeypatch)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    assert rc == 3 and out == "", (rc, out, err)
    lines = _sr_lines(err)
    assert len(lines) == 1 and lines[0].startswith("store_read: refused (") and "permission" in lines[0], err
    assert "direct-ro" not in err
    assert opens == [], "a permission-broken socket is not 'nothing is listening': no direct open"


# ------------------------------------------------------------------------------------------ A2: install_selfcheck

def test_a2_install_selfcheck_refuses_on_a_permission_ping_and_never_opens_the_store(monkeypatch):
    home = _mkdtemp("perm5164-isc-")
    try:
        _isc_store(home, SEED_NODES)
        _set_flag(home, ISC_FLAG)
        monkeypatch.setenv("ENGRAM_HOME", str(home))
        monkeypatch.setenv("HOME", str(home))
        for var in ("CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(ec, "read", lambda *a, **k: _un("permission"))
        mod = _load(SELFCHECK, "install_selfcheck_5164")
        ctx = mod.Ctx("installed", home, home, home / "claude", 5)
        checks = [(n, f) for n, f in mod.PHASE_CHECKS["installed"] if n in ("graph-opens", "seed-ids-present")]
        del _OPENS[:]
        _WATCH["store"] = os.path.realpath(str(home / "knowledge.db"))
        _WATCH["thread"] = threading.get_ident()
        try:
            results = mod.run_checks(checks, ctx)
        finally:
            _WATCH["store"] = None
        opens = list(_OPENS)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    statuses = {r["name"]: r["status"] for r in results}
    assert statuses == {"graph-opens": "FAIL", "seed-ids-present": "FAIL"}, results
    assert "permission" in results[0]["detail"], results[0]
    assert "path: direct" not in results[0]["detail"], results[0]
    assert opens == [], "no direct open beside an owner nobody here can reach"


# ------------------------------------------------------------------------------------------ A3: config-missing

@pytest.fixture
def cm_home(monkeypatch):
    d = _mkdtemp("perm5164-cm-")
    monkeypatch.setenv("ENGRAM_HOME", str(d))
    monkeypatch.setenv("HOME", str(d))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(engram_core, "DATA_DIR", d)
    monkeypatch.setattr(engram_core, "DB_PATH", d / "knowledge.db")
    monkeypatch.setattr(engram_core, "CONFIG_PATH", d / "config.json")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_a3_config_missing_declines_on_a_permission_ping_opens_nothing_and_never_says_damaged(cm_home, monkeypatch):
    no_nodes_table(cm_home)  # a direct open would classify this `damaged`: either mistake is visible
    monkeypatch.setattr(flags, "DEFAULT_ON", frozenset(flags.DEFAULT_ON | {CM_KEY}))
    script = OwnerScript(monkeypatch, {"ping": _unavailable("permission")})
    opens = Opens(monkeypatch, cm_home / "knowledge.db")
    assert engram_core._ask_owner_for_store_class()[0] == "declined"
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    text = str(exc)
    assert DECLINED in text and "permission" in text, text
    assert DAMAGED_PHRASE not in text and DIRECT_NOTE not in text, text
    assert script.names() == ["ping", "ping"], script.calls  # one per call above, never a store_class
    assert opens.targets == []


# ------------------------------------------------------------------------------------------ B1, B2, B3: _owner_read

class Err(Exception):
    pass


def _spec(home=Path("/h")):
    return owner_read.OwnerReadSpec(flag_key="k", error_cls=Err, home=home, never_empty="")


def test_b1_snapshot_permission_reached_nothing_and_does_not_license_a_direct_open(monkeypatch, tmp_path):
    monkeypatch.setattr(ec, "read", lambda *a, **k: _un("permission"))
    with pytest.raises(Err) as e:
        owner_read.snapshot(_spec(tmp_path), tmp_path / "snap.db")
    msg = str(e.value)
    assert "permission" in msg and "no snapshot request was sent" in msg and "nothing was archived" in msg, msg
    assert "Not reading the store directly" in msg, msg
    assert "INDETERMINATE" not in msg and "Start the owner" not in msg, msg
    assert NOT_HELP in msg, msg
    assert (e.value.owner_reason, e.value.owner_commit) == ("permission", None)
    assert not getattr(e.value, "owner_down", False), "that tag is licence to open the store directly"


def test_b1_control_snapshot_down_still_says_start_the_owner_and_sets_owner_down(monkeypatch, tmp_path):
    monkeypatch.setattr(ec, "read", lambda *a, **k: _un("down"))
    with pytest.raises(Err) as e:
        owner_read.snapshot(_spec(tmp_path), tmp_path / "snap.db")
    assert "Start the owner" in str(e.value) and e.value.owner_down is True
    assert e.value.owner_reason == "down"


def test_b2_write_permission_was_not_sent_and_nothing_was_written(monkeypatch):
    monkeypatch.setattr(ec, "write", lambda *a, **k: _un("permission"))
    with pytest.raises(Err) as e:
        owner_read.write(_spec(), "m", {}, request_id="r")
    msg = str(e.value)
    assert "permission" in msg and "the m request was not sent and nothing was written" in msg, msg
    assert "Not writing the store directly" in msg, msg
    assert "INDETERMINATE" not in msg and "may or may not have committed" not in msg, msg
    assert "Start the owner" not in msg and NOT_HELP in msg, msg
    assert (e.value.owner_reason, e.value.owner_commit) == ("permission", None)
    assert not getattr(e.value, "owner_down", False)


def test_b2_control_write_timeout_is_still_indeterminate(monkeypatch):
    monkeypatch.setattr(ec, "write", lambda *a, **k: _un("timeout"))
    with pytest.raises(Err) as e:
        owner_read.write(_spec(), "m", {}, request_id="r")
    assert "INDETERMINATE" in str(e.value) and e.value.owner_commit == "indeterminate"


def test_b3_failure_names_the_permission_remedy_never_start_the_owner():
    err = owner_read.failure(_spec(), ec, _un("permission"))
    msg = str(err)
    assert "permission" in msg and NOT_HELP in msg, msg
    assert "start the owner" not in msg, msg
    # `.reason` of a Rejected is not an Unavailable: the branch is keyed on the client's own class
    ctl = str(owner_read.failure(_spec(), ec, _un("down")))
    assert "start the owner" in ctl, ctl


# ------------------------------------------------------------------------------------------ B4: fts_integrity_check

def test_b4_ping_gives_permission_its_own_state_not_inconclusive_and_not_down(monkeypatch, tmp_path):
    monkeypatch.setattr(ec, "read", lambda *a, **k: _un("permission"))
    state, detail = fts._ping(fts.owner_read.OwnerReadSpec(
        flag_key=fts.FLAG_KEY, error_cls=fts.FtsOwnerError, home=tmp_path, never_empty=""))
    assert state == "permission", (state, detail)


@pytest.mark.parametrize("reason,state", [("down", "down"), ("timeout", "inconclusive")])
def test_b4_control_the_other_reasons_keep_their_states(monkeypatch, tmp_path, reason, state):
    monkeypatch.setattr(ec, "read", lambda *a, **k: _un(reason))
    got, _ = fts._ping(fts.owner_read.OwnerReadSpec(
        flag_key=fts.FLAG_KEY, error_cls=fts.FtsOwnerError, home=tmp_path, never_empty=""))
    assert got == state


def test_b4_main_skips_with_its_own_line_and_the_down_exit_code_and_opens_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fts.owner_read, "engram_home", lambda: tmp_path)
    monkeypatch.setattr(fts.owner_read, "flag_applies", lambda spec, db: True)
    monkeypatch.setattr(ec, "read", lambda *a, **k: _un("permission"))

    def _no_open(*a, **k):
        raise AssertionError("the store was opened")
    monkeypatch.setattr(fts, "_open_direct", _no_open)
    monkeypatch.setattr(fts, "_open_snapshot", _no_open)
    rc = fts._main(argparse.Namespace(db=None))
    out = capsys.readouterr().out
    assert rc == fts.SKIP_EXIT, (rc, out)
    assert out.startswith("SKIP fts-integrity:") and "permission" in out, out
    assert "inconclusive" not in out and "owner down" not in out, out
    assert NOT_HELP in out, out


# ------------------------------------------------------------------------------------------ B5, B6, B7: setup beside the owner

def _fake_client(ping):
    class Ok:
        pass

    class Unavailable:
        def __init__(self, reason):
            self.reason = reason
    ns = types.SimpleNamespace(Ok=Ok, Unavailable=Unavailable, socket_path_for_home=lambda h: "sock")
    ns.read = lambda *a, **k: ping(ns)
    return ns


@pytest.mark.parametrize("reason,expect", [
    ("permission", "permission"),
    ("down", "down"),
    ("timeout", "failing"),
])
def test_b5_the_setup_classifier_gives_permission_its_own_state(monkeypatch, reason, expect):
    monkeypatch.setattr(owner_read, "import_runtime", lambda module: _fake_client(lambda ns: ns.Unavailable(reason)))
    assert engram_core._classify_owner_for_setup() == expect


@pytest.fixture
def setup_home(monkeypatch):
    d = _mkdtemp("perm5164-su-")
    monkeypatch.setattr(engram_core, "DATA_DIR", d)
    monkeypatch.setattr(engram_core, "DB_PATH", d / "knowledge.db")
    monkeypatch.setattr(engram_core, "_setup_owner_failing_until", {})
    if hasattr(engram_core, "_setup_owner_failing_kind"):
        monkeypatch.setattr(engram_core, "_setup_owner_failing_kind", {})
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _store_at(home, version):
    con = sqlite3.connect(str(home / "knowledge.db"))
    try:
        con.execute("CREATE TABLE t (x)")
        con.execute("PRAGMA user_version = %d" % int(version))
        con.commit()
    finally:
        con.close()


def _decide_forced(monkeypatch, state, wait=None):
    monkeypatch.setattr(engram_core, "_classify_owner_for_setup", lambda *_a, **_k: state)
    asked = []

    def write(spec, method, params, request_id=None):
        asked.append(method)
        raise AssertionError("ensure_setup must not be asked for state %r" % state)
    monkeypatch.setattr(owner_read, "write", write)
    return asked


@pytest.mark.parametrize("hook", [False, True], ids=["server", "hook"])
def test_b6_permission_takes_the_safe_route_on_a_current_store(setup_home, monkeypatch, hook):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION)
    asked = _decide_forced(monkeypatch, "permission")
    wait = engram_core.SETUP_WAIT_HOOK if hook else engram_core.SETUP_WAIT_SERVER
    assert engram_core._decide_setup_beside_owner(wait) == ("current", None)
    assert asked == []


def test_b6_permission_refuses_a_behind_store_and_does_not_say_the_owner_is_up(setup_home, monkeypatch):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION - 1)
    _decide_forced(monkeypatch, "permission")
    with pytest.raises(engram_core.OwnerSetupRefused) as ei:
        engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
    msg = str(ei.value)
    assert "permission" in msg and "cannot reach" in msg and NOT_HELP in msg, msg
    assert "the engramd owner is up" not in msg, msg
    assert "restart the owner" not in msg.lower().replace(NOT_HELP, ""), msg
    assert str(engram_core.LATEST_SCHEMA_VERSION) in msg, msg


def test_b6_the_failing_state_keeps_its_owner_is_up_sentence(setup_home, monkeypatch):
    """Control for the parameterized lead sentence: `failing` still says the owner is up."""
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION - 1)
    _decide_forced(monkeypatch, "failing")
    with pytest.raises(engram_core.OwnerSetupRefused) as ei:
        engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
    assert "the engramd owner is up" in str(ei.value), str(ei.value)


def test_b6_the_cached_decision_after_a_permission_failure_does_not_say_the_owner_is_up(setup_home, monkeypatch):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION - 1)
    _decide_forced(monkeypatch, "permission")
    for _ in range(2):  # the second call is the cached "do not ping again" branch
        with pytest.raises(engram_core.OwnerSetupRefused) as ei:
            engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
        msg = str(ei.value)
        assert "the engramd owner is up" not in msg and "permission" in msg, msg


class _Clock:
    """A drivable stand-in for `time.monotonic` as `_decide_setup_beside_owner` reads it."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _kind_flip(setup_home, monkeypatch, first, second):
    """Decide with `first` cached, expire the cache entry by time, decide with `second`, then decide once more inside
    the new window (the cache-hit branch, which words itself from the cached kind); return the three messages."""
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION - 1)
    state = {"v": first}
    monkeypatch.setattr(engram_core, "_classify_owner_for_setup", lambda *_a, **_k: state["v"])
    monkeypatch.setattr(owner_read, "write", lambda *a, **k: pytest.fail("ensure_setup must not be asked"))
    clock = _Clock()
    monkeypatch.setattr(engram_core.time, "monotonic", clock)
    msgs = []
    for step, kind in enumerate((first, second, second)):
        state["v"] = kind
        if step == 1:
            clock.now += engram_core.SETUP_OWNER_FAILING_CACHE_S + 1.0  # the entry has expired
        elif step == 2:
            clock.now += 1.0  # inside the new window: nothing is classified, the cached kind words the message
        with pytest.raises(engram_core.OwnerSetupRefused) as ei:
            engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
        msgs.append(str(ei.value))
    return msgs


def test_b6_a_permission_decision_that_expires_is_followed_by_a_plain_failing_decision(setup_home, monkeypatch):
    first, second, cached = _kind_flip(setup_home, monkeypatch, "permission", "failing")
    assert "permission" in first and "the engramd owner is up" not in first, first
    assert "the engramd owner is up" in second, second
    assert NOT_HELP not in second and "cannot reach" not in second, second
    assert "the engramd owner is up" in cached and NOT_HELP not in cached, cached  # the cached kind flipped too


def test_b6_a_failing_decision_that_expires_is_followed_by_a_permission_decision(setup_home, monkeypatch):
    first, second, cached = _kind_flip(setup_home, monkeypatch, "failing", "permission")
    assert "the engramd owner is up" in first, first
    assert "permission" in second and "cannot reach" in second and NOT_HELP in second, second
    assert "the engramd owner is up" not in second, second
    assert "permission" in cached and NOT_HELP in cached and "the engramd owner is up" not in cached, cached


def test_b7_a_permission_failure_on_the_ensure_setup_write_takes_the_safe_route_never_direct(setup_home, monkeypatch):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION)
    monkeypatch.setattr(engram_core, "_classify_owner_for_setup", lambda *_a, **_k: "live")
    monkeypatch.setattr(ec, "write", lambda *a, **k: _un("permission"))
    route = engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
    assert route == ("current", None), route


def test_b7_a_permission_failure_on_the_write_refuses_a_behind_store_in_permission_words(setup_home, monkeypatch):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION - 1)
    monkeypatch.setattr(engram_core, "_classify_owner_for_setup", lambda *_a, **_k: "live")
    monkeypatch.setattr(ec, "write", lambda *a, **k: _un("permission"))
    with pytest.raises(engram_core.OwnerSetupRefused) as ei:
        engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER)
    msg = str(ei.value)
    assert "permission" in msg and "the engramd owner is up" not in msg, msg


def test_b7_control_a_down_failure_on_the_write_is_still_direct(setup_home, monkeypatch):
    _store_at(setup_home, engram_core.LATEST_SCHEMA_VERSION)
    monkeypatch.setattr(engram_core, "_classify_owner_for_setup", lambda *_a, **_k: "live")
    monkeypatch.setattr(ec, "write", lambda *a, **k: _un("down"))
    assert engram_core._decide_setup_beside_owner(engram_core.SETUP_WAIT_SERVER) == ("direct", None)


# ------------------------------------------------------------------------------------------ B8: the serving probe

def test_b8_a_permission_ping_is_ambiguous_at_once_and_never_notserving(monkeypatch):
    verdict, ncalls, elapsed = _run_serving_with_script(monkeypatch, [_FakeUnavailable("permission")])
    assert verdict.startswith("ambiguous:"), verdict
    assert not verdict.startswith("notserving"), verdict
    assert "permission" in verdict and NOT_HELP in verdict, verdict
    assert "\n" not in verdict, verdict
    assert ncalls == 1, "this caller cannot address the socket, and that stays true: no further polling, got %d" % ncalls
    assert elapsed < _probe_budget() / 2, "returned after %.2fs: it kept polling" % elapsed


def test_b8_a_rejected_permission_is_an_owner_that_answered_so_it_stays_budgeted_notserving(monkeypatch):
    """`serving()` matches `permission` by equality: a Rejected whose reason is `permission` (rendered
    `rejected-permission`) is an owner that ANSWERED, so it keeps the full polling budget -- never `ambiguous:`."""
    verdict, ncalls, elapsed = _run_serving_with_script(monkeypatch, [_FakeRejected("permission")])
    assert verdict.startswith("notserving:"), verdict
    assert not verdict.startswith("ambiguous"), verdict
    assert verdict.endswith("(last: rejected-permission)"), verdict
    assert ncalls > 1, "the full budget is still polled"
    assert elapsed >= _probe_budget() / 2, "returned after %.2fs: it did not use the window" % elapsed


def test_b8_control_down_still_polls_and_says_notserving_with_last_down(monkeypatch):
    verdict, ncalls, elapsed = _run_serving_with_script(monkeypatch, [_FakeUnavailable("down")])
    assert verdict == "notserving:no healthy ping answer within %gs (last: down)" % _probe_budget(), verdict
    assert ncalls > 1 and elapsed >= _probe_budget() / 2


# ------------------------------------------------------------------------------------------ the embedding repair route

def test_k1c_the_repair_route_keeps_a_permission_write_error_as_permission_with_no_commit(monkeypatch):
    spec = importlib.util.spec_from_file_location("embedding_repair_route_5164", str(SRC / "tools" / "_embedding_repair_route.py"))
    route = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, route)  # its dataclasses look their module up
    spec.loader.exec_module(route)
    exc = Exception("the owner socket is not reachable (permission)")
    exc.owner_reason = "permission"
    exc.owner_commit = None
    typed = route._from_owner(exc, "r")
    assert isinstance(typed, route.OwnerUnavailable), typed
    assert typed.reason == "permission", typed.reason
    assert typed.commit is None, typed.commit
    assert typed.request_id == "r"
