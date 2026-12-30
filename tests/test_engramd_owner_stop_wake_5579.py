"""The engramd owner stops at once, and a request in progress still answers (#5579).

The numbers in the test names are the cells of the contract. A "delivered" reply is one that is already readable
on the client socket at the moment stop() returns: `main()` ends the process after that, so a reply sent later
would be lost.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import select
import selectors
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner, requires_supported_owner
from _owner_store import seed_current_store

_SRC_ENGRAM = str(Path(__file__).resolve().parent.parent / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402

pytestmark = requires_supported_owner

GRACE = 0.2
WAIT = 10.0  # the limit of every wait in this file that is expected to end long before


@pytest.fixture
def home():
    d = tempfile.mkdtemp(prefix="osw-")  # short: AF_UNIX path limits
    seed_current_store(d)
    try:
        yield Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def make_owner(home):
    owners = []

    def make(**kw):
        kw.setdefault("request_deadline", 5.0)
        owner = eo.EngramdOwner(home, **kw)
        owners.append(owner)
        return owner

    try:
        yield make
    finally:
        for owner in owners:
            if owner._accept_thread is not None and owner._accept_thread.ident is not None:
                owner.stop()


def _start(owner):
    owner.start(install_signal_handlers=False)
    return owner


class Client:
    def __init__(self, owner):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(WAIT)
        self.sock.connect(str(owner.socket_path))

    def send(self, method="ping", params=None):
        request = {"contract_version": ec.CONTRACT_VERSION, "method": method, "params": params or {}}
        self.sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
        return self

    def delivered(self) -> bool:
        return bool(select.select([self.sock], [], [], 0)[0])

    def reply(self):
        """The reply dict, or None if the connection was closed without a complete line."""
        data = b""
        while b"\n" not in data:
            try:
                chunk = self.sock.recv(65536)
            except ConnectionResetError:
                return None
            if not chunk:
                return None
            data += chunk
        return json.loads(data)

    def close(self):
        self.sock.close()


@pytest.fixture
def client():
    clients = []

    def make(owner):
        clients.append(Client(owner))
        return clients[-1]

    try:
        yield make
    finally:
        for c in clients:
            c.close()


def _wait_until(pred, timeout: float = WAIT) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _timed_stop(owner) -> float:
    started = time.monotonic()
    owner.stop()
    return time.monotonic() - started


def _cleaned_event(owner) -> threading.Event:
    """Set when `_cleanup` of `owner` has returned."""
    cleaned = threading.Event()
    real = owner._cleanup

    def cleanup():
        real()
        cleaned.set()

    owner._cleanup = cleanup
    return cleaned


def _pair_is_closed(owner) -> bool:
    ends = (getattr(owner, "_wake_r", None), getattr(owner, "_wake_w", None))
    return all(end is None or end.fileno() == -1 for end in ends)


def _fd_dir() -> str:
    """The folder that lists this process's open descriptors: a Mac has no /proc."""
    return "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"


def _fd_path(name: str) -> str:
    """The path behind the entry `name` of `_fd_dir()`. Raises OSError or ValueError if it cannot be asked."""
    if sys.platform != "darwin":
        return os.readlink(f"{_fd_dir()}/{name}")
    # A Mac's /dev/fd entries are no links: F_GETPATH (50) asks the descriptor itself.
    raw = fcntl.fcntl(int(name), getattr(fcntl, "F_GETPATH", 50), bytes(1024))
    return os.fsdecode(raw.split(b"\0", 1)[0])


def _fd_count() -> int:
    return len(os.listdir(_fd_dir()))


def _store_files_open(home: Path) -> list:
    store = os.path.realpath(home / "knowledge.db")
    found = []
    for name in os.listdir(_fd_dir()):
        try:
            target = _fd_path(name)
        except (OSError, ValueError):
            continue
        if target in (store, store + "-wal", store + "-shm"):
            found.append(target)
    return found


@pytest.fixture
def wide_grace(monkeypatch):
    """A grace of 1 s for the cells whose reply must be sent inside it, so that a loaded host has room."""
    monkeypatch.setattr(eo, "STOP_ANSWER_GRACE_S", 1.0, raising=False)
    return 1.0


# -- 1 ----------------------------------------------------------------------------------------------


def test_cell_01_an_idle_owner_with_a_long_poll_interval_stops_at_once(make_owner):
    owner = _start(make_owner(accept_poll_interval=5.0))
    time.sleep(0.2)  # the accept loop is inside its wait
    assert _timed_stop(owner) < 1.0
    assert not owner._accept_thread.is_alive()


# -- 2 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("handler", ["fresh", "reused"])
def test_cell_02_a_request_in_progress_gets_its_answer_before_stop_returns(
        make_owner, client, wide_grace, handler):
    owner = _start(make_owner())
    cleaned = _cleaned_event(owner)
    if handler == "reused":
        assert client(owner).send().reply()["status"] == "ok"
        assert _wait_until(lambda: owner._idle == 1)
    entered = threading.Event()
    real = owner._handle_ping

    def ping(params, deadline):
        entered.set()
        assert cleaned.wait(WAIT)
        time.sleep(0.05)
        return real(params, deadline)

    owner._handle_ping = ping
    c = client(owner).send()
    assert entered.wait(WAIT)
    owner.stop()
    assert c.delivered(), "stop() returned before the answer was sent"
    assert c.reply()["status"] == "ok"
    assert owner._busy == 0


def test_cell_02_a_request_whose_handler_has_not_run_yet_is_already_busy(make_owner, client, wide_grace):
    """The connection is accepted and handed to a new thread that has not reached the handler at stop()."""
    owner = _start(make_owner())
    cleaned = _cleaned_event(owner)
    entered = threading.Event()
    real = owner._worker

    def worker(conn):
        entered.set()
        assert cleaned.wait(WAIT)
        time.sleep(0.05)
        real(conn)

    owner._worker = worker
    c = client(owner).send()
    assert entered.wait(WAIT)
    owner.stop()
    assert c.delivered(), "stop() returned before the answer was sent"
    assert c.reply()["status"] == "ok"


# -- 3 ----------------------------------------------------------------------------------------------


def test_cell_03_a_silent_client_delays_stop_by_the_grace_and_no_longer(make_owner, client):
    owner = _start(make_owner(accept_poll_interval=0.01))
    entered = threading.Event()
    real = owner._handle_connection

    def handle(conn):
        entered.set()
        real(conn)

    owner._handle_connection = handle
    client(owner)
    assert entered.wait(WAIT)
    elapsed = _timed_stop(owner)
    assert elapsed >= GRACE * 0.95, f"stop() did not wait the grace: {elapsed:.3f} s"
    assert elapsed < 1.5, f"stop() waited past the grace: {elapsed:.3f} s"


# -- 4 ----------------------------------------------------------------------------------------------


def _stop_with_the_loop_held(owner, release):
    stopper = threading.Thread(target=owner.stop, daemon=True)
    stopper.start()
    assert owner._shutdown.wait(WAIT)
    release.set()
    stopper.join(WAIT)
    assert not stopper.is_alive()


def _handled_spy(owner) -> list:
    handled = []
    real = owner._handle_connection

    def handle(conn):
        handled.append(1)
        real(conn)

    owner._handle_connection = handle
    return handled


def test_cell_04_a_connection_queued_with_the_stop_is_closed_and_not_handled(make_owner, client):
    """The accept loop is held while it dispatches another connection, so the second one stays queued."""
    owner = _start(make_owner())
    handled = _handled_spy(owner)
    held, release = threading.Event(), threading.Event()
    real = owner._dispatch_connection

    def dispatch(conn):
        held.set()
        assert release.wait(WAIT)
        real(conn)

    owner._dispatch_connection = dispatch
    first = client(owner).send()
    assert held.wait(WAIT)
    queued = client(owner).send()
    _stop_with_the_loop_held(owner, release)
    assert queued.reply() is None
    assert first.reply()["status"] == "ok"
    assert len(handled) == 1


def test_cell_04_a_stop_that_lands_between_the_wait_and_accept_wins(make_owner, client, monkeypatch):
    """The accept loop is held after its wait has reported the listening socket as ready."""
    held, release = threading.Event(), threading.Event()
    target = {}

    class HeldSelector(selectors.DefaultSelector):
        def select(self, timeout=None):
            ready = super().select(timeout)
            owner = target.get("owner")
            if owner is not None and any(key.fileobj is owner._server for key, _ in ready):
                held.set()
                assert release.wait(WAIT)
            return ready

    monkeypatch.setattr(selectors, "DefaultSelector", HeldSelector)
    owner = _start(make_owner())
    handled = _handled_spy(owner)
    target["owner"] = owner
    queued = client(owner).send()
    assert held.wait(2.0), "the accept loop never waited on a selector"
    _stop_with_the_loop_held(owner, release)
    assert queued.reply() is None
    assert handled == []


# -- 5 ----------------------------------------------------------------------------------------------


def test_cell_05a_a_second_stop_is_harmless(make_owner):
    owner = _start(make_owner())
    owner.stop()
    owner.stop()
    assert not owner.socket_path.exists()
    assert _pair_is_closed(owner)


def test_cell_05a_stop_on_an_owner_that_was_never_started_is_harmless(make_owner):
    owner = make_owner()
    owner.stop()
    owner.stop()


def test_cell_05b_a_stop_entered_again_while_the_lock_is_held_returns(make_owner):
    owner = _start(make_owner())
    real = owner._close_store_connections_locked
    entered_again = []

    def close_locked():
        if not entered_again:
            entered_again.append(1)
            owner.stop()  # what a second signal does
        real()

    owner._close_store_connections_locked = close_locked
    stopper = threading.Thread(target=owner.stop, daemon=True)
    stopper.start()
    stopper.join(5.0)
    hung = stopper.is_alive()
    if hung:
        owner._owner_lock.release()  # frees the stuck thread, so the suite goes on
        stopper.join(WAIT)
    assert not hung, "the second stop() waited for the lock its own thread holds"
    assert entered_again == [1]
    assert owner._owner_conn is None


def test_cell_05c_a_stop_requested_during_start_runs_when_start_is_done(make_owner):
    owner = make_owner()
    real = owner._write_pidfile

    def write_pidfile():
        real()
        owner._handle_signal(signal.SIGTERM, None)

    owner._write_pidfile = write_pidfile
    _start(owner)
    assert owner._shutdown.is_set()
    assert not owner._accept_thread.is_alive()
    assert not owner.socket_path.exists()
    assert not owner.pid_path.exists()
    assert _pair_is_closed(owner)


def test_cell_05d_a_start_that_fails_at_the_accept_thread_closes_the_pair(make_owner, monkeypatch):
    real_start = threading.Thread.start
    made = []
    real_pair = socket.socketpair

    def pair(*a, **kw):
        made.extend(real_pair(*a, **kw))
        return tuple(made[-2:])

    def start(self):
        if getattr(getattr(self, "_target", None), "__name__", "") == "_accept_loop":
            raise RuntimeError("cannot start the accept thread")
        real_start(self)

    monkeypatch.setattr(socket, "socketpair", pair)
    monkeypatch.setattr(threading.Thread, "start", start)
    owner = make_owner()
    with pytest.raises(RuntimeError, match="accept thread"):
        _start(owner)
    assert len(made) == 2, "start() made no wake-up pair"
    assert [end.fileno() for end in made] == [-1, -1]
    owner.stop()


# -- 6 ----------------------------------------------------------------------------------------------


class _CannotSend:
    def __init__(self, end):
        self.end = end

    def send(self, data):
        raise OSError("broken by the test")

    def fileno(self):
        return self.end.fileno()

    def close(self):
        self.end.close()


def test_cell_06_stop_ends_within_the_poll_interval_when_the_byte_cannot_be_sent(make_owner):
    owner = _start(make_owner(accept_poll_interval=0.5))
    if getattr(owner, "_wake_w", None) is not None:
        owner._wake_w = _CannotSend(owner._wake_w)
    time.sleep(0.1)
    assert _timed_stop(owner) < 0.5 + 1.0
    assert not owner._accept_thread.is_alive()
    assert _pair_is_closed(owner)


# -- 7 ----------------------------------------------------------------------------------------------


@requires_linux_owner
def test_cell_07_thirty_starts_and_stops_leave_the_number_of_open_files(make_owner, monkeypatch):
    selectors_made = []  # held here, so that only close() can free one

    class KeptSelector(selectors.DefaultSelector):
        def __init__(self):
            super().__init__()
            selectors_made.append(self)

    monkeypatch.setattr(selectors, "DefaultSelector", KeptSelector)
    owners = []  # held, so that no socket is closed by garbage collection

    def cycle():
        owners.append(_start(make_owner()))
        owners[-1].stop()

    cycle()  # the first one may import and open things that stay
    before = _fd_count()
    for _ in range(30):
        cycle()
    assert _fd_count() == before


def test_the_open_store_file_helper_names_a_file_that_is_open(tmp_path):
    """Not blind: an empty answer from `_store_files_open` must mean that no store file is open."""
    with open(tmp_path / "knowledge.db", "wb"):
        assert _store_files_open(tmp_path) == [os.path.realpath(tmp_path / "knowledge.db")]
    assert _store_files_open(tmp_path) == []


# -- 8 ----------------------------------------------------------------------------------------------


class _CountingServer:
    def __init__(self, server, calls):
        self.server, self.calls = server, calls

    def accept(self):
        self.calls.append(1)
        return self.server.accept()

    def __getattr__(self, name):
        return getattr(self.server, name)


def test_cell_08_an_idle_accept_loop_waits_no_more_often_than_the_poll_interval(make_owner, monkeypatch):
    waits, accepts = [], []

    class CountedSelector(selectors.DefaultSelector):
        def select(self, timeout=None):
            waits.append(1)
            return super().select(timeout)

    monkeypatch.setattr(selectors, "DefaultSelector", CountedSelector)
    owner = _start(make_owner())
    real_server = owner._server
    owner._server = _CountingServer(real_server, accepts)
    try:
        time.sleep(0.3)
        del waits[:], accepts[:]
        time.sleep(1.0)
        counted = max(len(waits), len(accepts))
    finally:
        owner._server = real_server
    most = 1.0 / eo.ACCEPT_POLL_INTERVAL + 2
    assert 1 <= counted <= most, f"{len(waits)} waits and {len(accepts)} accepts in 1 s"


def test_a_closed_listener_ends_the_accept_loop(make_owner):
    """As before the wake-up: without a stop(), a listener closed under the loop ends it."""
    owner = _start(make_owner())
    time.sleep(0.1)
    owner._server.close()
    owner._accept_thread.join(2.0)
    assert not owner._accept_thread.is_alive()


# -- 9 ----------------------------------------------------------------------------------------------


def test_cell_09_a_request_that_waits_for_the_owner_lock_past_the_grace_answers(make_owner, client, wide_grace):
    owner = _start(make_owner())
    entered = threading.Event()
    real = owner._handle_ping

    def ping(params, deadline):
        entered.set()
        with owner._owner_lock:
            pass
        time.sleep(0.1)  # the time to build and send the reply
        return real(params, deadline)

    owner._handle_ping = ping
    owner._owner_lock.acquire()
    c = client(owner).send()
    assert entered.wait(WAIT)
    free = threading.Timer(wide_grace * 1.5, owner._owner_lock.release)
    free.start()
    try:
        owner.stop()
        assert c.delivered(), "stop() returned before the answer was sent"
        assert c.reply()["status"] == "ok"
    finally:
        free.join(WAIT)


def test_cell_09_a_request_that_holds_the_owner_lock_past_the_grace_answers(make_owner, client, wide_grace):
    owner = _start(make_owner())
    entered = threading.Event()
    real = owner._handle_ping

    def ping(params, deadline):
        with owner._owner_lock:
            entered.set()
            time.sleep(wide_grace * 1.5)  # a slow write
        time.sleep(0.1)
        return real(params, deadline)

    owner._handle_ping = ping
    c = client(owner).send()
    assert entered.wait(WAIT)
    owner.stop()
    assert c.delivered(), "stop() returned before the answer was sent"
    assert c.reply()["status"] == "ok"


# -- 10, 11 -----------------------------------------------------------------------------------------


def _hold_until_cleaned(owner, name: str, monkeypatch):
    """`owner.<name>` waits until the cleanup is done. -> (entered, opened): `opened` lists every database opened
    from that point on."""
    cleaned = _cleaned_event(owner)
    entered, opened = threading.Event(), []
    real = getattr(owner, name)
    real_connect = sqlite3.connect

    def connect(database, *a, **kw):
        opened.append(str(database))
        return real_connect(database, *a, **kw)

    def late(*a, **kw):
        entered.set()
        assert cleaned.wait(WAIT)
        monkeypatch.setattr(sqlite3, "connect", connect)
        return real(*a, **kw)

    setattr(owner, name, late)
    return entered, opened


def test_cell_10_a_write_that_gets_the_lock_after_the_cleanup_opens_no_database(make_owner, client, monkeypatch):
    owner = _start(make_owner())
    entered, opened = _hold_until_cleaned(owner, "_owner_write", monkeypatch)
    c = client(owner).send("advance_moment_cursor", {"person_id": "someone", "from_cursor": 0})
    assert entered.wait(WAIT)
    owner.stop()
    reply = c.reply()
    assert (reply["status"], reply["reason"]) == ("rejected", "advance_moment_cursor_owner_stopping")
    assert opened == []


def test_cell_11_a_snapshot_that_gets_the_lock_after_the_cleanup_leaves_no_file(
        make_owner, client, monkeypatch, tmp_path):
    owner = _start(make_owner())
    entered, opened = _hold_until_cleaned(owner, "_handle_snapshot", monkeypatch)
    c = client(owner).send("snapshot", {"dest_path": str(tmp_path / "copy.db")})
    assert entered.wait(WAIT)
    owner.stop()
    reply = c.reply()
    assert (reply["status"], reply["reason"]) == ("rejected", "owner_stopping"), reply
    assert list(tmp_path.iterdir()) == []
    assert opened == []


class _GatedOwnerLock:
    """`_owner_lock`, but a thread that takes it from `_handle_snapshot` first reports the attempt and then
    waits for `may`: it waits for the lock while every other thread gets it."""

    def __init__(self, lock, may: threading.Event):
        self.lock, self.may = lock, may
        self.attempted = threading.Event()

    def __enter__(self):
        if sys._getframe(1).f_code.co_name == "_handle_snapshot":
            self.attempted.set()
            assert self.may.wait(WAIT)
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()

    def acquire(self, *a, **kw):
        return self.lock.acquire(*a, **kw)

    def release(self):
        self.lock.release()


def test_cell_11_a_snapshot_that_already_waits_for_the_lock_at_the_cleanup_leaves_no_file(
        make_owner, client, tmp_path):
    owner = _start(make_owner())
    cleaned = _cleaned_event(owner)
    gate = _GatedOwnerLock(owner._owner_lock, cleaned)
    owner._owner_lock = gate
    c = client(owner).send("snapshot", {"dest_path": str(tmp_path / "copy.db")})
    assert gate.attempted.wait(WAIT), "the snapshot never asked for the lock"
    assert list(tmp_path.iterdir()), "the temporary file is not there yet"
    owner.stop()
    reply = c.reply()
    assert (reply["status"], reply["reason"]) == ("rejected", "owner_stopping"), reply
    assert list(tmp_path.iterdir()) == []


# -- 12 ---------------------------------------------------------------------------------------------

_LATE_READS = {
    "tool_read": ("engram_list", {"payload_json": "{}"}),
    "pending_count": ("cascade_unblock_pending_count", {"targets": ["a"]}),
}


def _late_open(owner, client, monkeypatch, which: str):
    """A read whose connection open ends after `_retire_lane` gave up. -> (reply, the connections opened)."""
    monkeypatch.setattr(eo, "TOOL_READ_CLOSE_WAIT_S", 0.05)
    cleaned = _cleaned_event(owner)
    entered, opened = threading.Event(), []

    def load_vec(core, conn, lane):
        opened.append(conn)
        entered.set()
        assert cleaned.wait(WAIT)
        return False

    monkeypatch.setattr(eo, "_load_tool_read_vec", load_vec)
    method, params = _LATE_READS[which]
    c = client(owner).send(method, params)
    assert entered.wait(WAIT), "the read opened no connection"
    owner.stop()
    assert cleaned.is_set()
    return c.reply(), opened


@requires_linux_owner
@pytest.mark.parametrize("which", sorted(_LATE_READS))
def test_cell_12_a_read_connection_opened_after_the_cleanup_is_closed(make_owner, client, monkeypatch, home, which):
    owner = _start(make_owner())
    reply, opened = _late_open(owner, client, monkeypatch, which)
    assert (reply["status"], reply["reason"]) == ("rejected", "owner_stopping"), reply
    assert _wait_until(lambda: owner._busy == 0)
    for lane in (owner._light, owner._heavy):
        assert lane.conn is None and lane.lent is None
    assert len(opened) == 1
    assert _store_files_open(home) == []


@pytest.mark.parametrize("which", sorted(_LATE_READS))
def test_cell_12_a_displaced_owner_parks_the_late_connection(make_owner, client, monkeypatch, which):
    owner = _start(make_owner())
    kept = []
    monkeypatch.setattr(eo, "_DISPLACED_CONNECTIONS_KEEPALIVE", kept)
    real = owner._close_store_connections_locked

    def close_locked():
        owner._displaced = True
        real()

    owner._close_store_connections_locked = close_locked
    try:
        reply, opened = _late_open(owner, client, monkeypatch, which)
        assert (reply["status"], reply["reason"]) == ("rejected", "owner_stopping"), reply
        assert opened[0] in kept
        opened[0].execute("SELECT 1")  # raises on a closed connection
        assert owner._light.conn is None and owner._heavy.conn is None
    finally:
        for conn in kept:
            conn.close()
        owner._release_maint_lock()


# -- 13 ---------------------------------------------------------------------------------------------


def test_cell_13_a_handler_thread_that_cannot_start_does_not_end_the_accept_loop(
        make_owner, client, monkeypatch, caplog):
    owner = _start(make_owner())
    real_start = threading.Thread.start
    refused = []

    def start(self):
        if self.name.startswith(eo.WORKER_THREAD_PREFIX) and not refused:
            refused.append(1)
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    assert client(owner).reply() is None  # nothing is sent: the owner closes this connection at once
    assert refused == [1]
    assert client(owner).send().reply()["status"] == "ok"
    assert _wait_until(lambda: owner._busy == 0)
    assert len([r for r in caplog.records if "handler thread" in r.getMessage()]) == 1


# -- the selector is made by start() ----------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("where", ["constructor", "second_register"])
def test_a_start_that_cannot_make_the_selector_raises_and_leaves_nothing(make_owner, client, monkeypatch, where):
    _start(make_owner()).stop()  # the first start may open things that stay
    before = _fd_count()
    made = []  # held, so that only close() can free one

    class Full(selectors.DefaultSelector):
        def __init__(self):
            if where == "constructor":
                raise OSError(errno.EMFILE, "no descriptor for the selector")
            super().__init__()
            self.registered = 0
            made.append(self)

        def register(self, *a, **kw):
            self.registered += 1
            if self.registered == 2:
                raise OSError(errno.EMFILE, "the second register fails")
            return super().register(*a, **kw)

    with monkeypatch.context() as m:
        m.setattr(selectors, "DefaultSelector", Full)
        owner = make_owner()
        with pytest.raises(OSError) as refused:
            _start(owner)
    assert refused.value.errno == errno.EMFILE
    assert owner._accept_thread is None
    assert _pair_is_closed(owner)
    assert [s.get_map() for s in made] == [None] * len(made), "the selector was not closed"
    assert not owner.socket_path.exists()
    assert not owner.pid_path.exists()
    assert _fd_count() == before
    again = _start(make_owner())  # this needs the maintenance lock to be free
    assert client(again).send().reply()["status"] == "ok"


# -- accept() fails ---------------------------------------------------------------------------------


def _failing_accept(monkeypatch, owner, fails=lambda n: True, code=errno.EMFILE) -> list:
    """accept() on the owner's listener raises for every call number (1, 2, ...) that `fails` picks.
    -> one entry per call."""
    calls = []
    real = socket.socket.accept

    def accept(sock):
        if sock is owner._server:
            calls.append(1)
            if fails(len(calls)):
                raise OSError(code, os.strerror(code))
        return real(sock)

    monkeypatch.setattr(socket.socket, "accept", accept)
    return calls


def _accept_lines(caplog) -> list:
    return [r.getMessage() for r in caplog.records if "accept()" in r.getMessage()]


def test_an_accept_that_fails_for_a_while_is_tried_again_and_logged_once(make_owner, client, monkeypatch, caplog):
    owner = _start(make_owner(accept_poll_interval=0.05))
    calls = _failing_accept(monkeypatch, owner, lambda n: n <= 3)
    assert client(owner).send().reply()["status"] == "ok"
    assert len(calls) == 4
    assert len(_accept_lines(caplog)) == 1


def test_an_aborted_connection_does_not_end_the_accept_loop(make_owner, client, monkeypatch):
    owner = _start(make_owner())
    _failing_accept(monkeypatch, owner, lambda n: n == 1, code=errno.ECONNABORTED)
    assert client(owner).send().reply()["status"] == "ok"
    assert client(owner).send().reply()["status"] == "ok"


def test_an_accept_that_keeps_failing_does_not_spin(make_owner, client, monkeypatch):
    owner = _start(make_owner())
    calls = _failing_accept(monkeypatch, owner)
    client(owner)  # stays queued, so the listener stays readable
    assert _wait_until(lambda: calls)
    del calls[:]
    time.sleep(1.0)
    tried = len(calls)
    assert 2 <= tried <= 1.0 / eo.ACCEPT_POLL_INTERVAL + 2, f"{tried} tries in 1 s"


def test_stop_ends_the_wait_after_a_failed_accept_at_once(make_owner, client, monkeypatch):
    owner = _start(make_owner(accept_poll_interval=5.0))
    calls = _failing_accept(monkeypatch, owner)
    client(owner)
    assert _wait_until(lambda: calls)
    time.sleep(0.1)  # the accept loop is inside its wait
    assert _timed_stop(owner) < 0.5
    assert not owner._accept_thread.is_alive()
    assert len(calls) == 1


def test_a_long_run_of_accept_failures_logs_one_line_per_log_interval(make_owner, client, monkeypatch, caplog):
    # 1.5 s: on a Mac a 20 ms wait can take about 115 ms, and each line needs several failures before it.
    monkeypatch.setattr(eo, "ACCEPT_ERROR_LOG_INTERVAL_S", 1.5, raising=False)
    owner = _start(make_owner(accept_poll_interval=0.02))
    calls = _failing_accept(monkeypatch, owner)
    client(owner)
    assert _wait_until(lambda: len(_accept_lines(caplog)) >= 3, timeout=3 * WAIT)  # three lines: about 3.5 s
    owner.stop()
    lines = _accept_lines(caplog)
    assert len(calls) >= 3 * len(lines), f"{len(lines)} lines for {len(calls)} failures"
    missed = [int(re.search(r"(\d+) not logged", line).group(1)) for line in lines]
    assert missed[0] == 0 and all(n > 0 for n in missed[1:]), missed
    assert sum(missed) + len(lines) <= len(calls)


def test_an_accept_that_works_ends_the_run_of_failures(make_owner, client, monkeypatch, caplog):
    owner = _start(make_owner(accept_poll_interval=0.05))
    calls = _failing_accept(monkeypatch, owner, lambda n: n in (1, 2, 4))
    assert client(owner).send().reply()["status"] == "ok"
    assert client(owner).send().reply()["status"] == "ok"
    assert len(calls) == 5
    assert len(_accept_lines(caplog)) == 2


# -- a second stop() from another thread ------------------------------------------------------------


def test_a_stop_from_another_thread_does_not_return_before_the_cleanup_is_done(make_owner):
    owner = _start(make_owner())
    held, release = threading.Event(), threading.Event()
    real = owner._close_store_connections_locked

    def close_locked():
        held.set()
        assert release.wait(WAIT)
        real()

    owner._close_store_connections_locked = close_locked
    first = threading.Thread(target=owner.stop, daemon=True)
    first.start()
    assert held.wait(WAIT)
    second = threading.Thread(target=owner.stop, daemon=True)
    second.start()
    second.join(0.3)
    returned_early = not second.is_alive()
    release.set()
    first.join(WAIT)
    second.join(WAIT)
    assert not returned_early, "the second stop() returned while the first was still in the cleanup"
    assert not first.is_alive() and not second.is_alive()
    assert not owner.socket_path.exists()
    assert _pair_is_closed(owner)
    assert owner._owner_conn is None


# -- the grace ends when the handlers are done ------------------------------------------------------


def test_stop_returns_as_soon_as_the_busy_handler_has_answered(make_owner, client, monkeypatch):
    monkeypatch.setattr(eo, "STOP_ANSWER_GRACE_S", 5.0)
    owner = _start(make_owner())
    cleaned = _cleaned_event(owner)
    entered = threading.Event()
    real = owner._handle_ping

    def ping(params, deadline):
        entered.set()
        assert cleaned.wait(WAIT)
        time.sleep(0.2)
        return real(params, deadline)

    owner._handle_ping = ping
    c = client(owner).send()
    assert entered.wait(WAIT)
    assert _timed_stop(owner) < 2.0
    assert c.delivered(), "stop() returned before the answer was sent"
    assert c.reply()["status"] == "ok"
