"""#4943: the recall daemon's socket is owner-only whatever the process umask.

The recall (surface) daemon binds ``recall-daemon.sock`` directly in
ENGRAM_HOME. Before the fix it never set the socket's mode, so the mode was
whatever the umask produced: 0755 under umask 022 (owner-only in effect,
because connecting to a UNIX socket needs write on the inode), but 0775
under 002 and 0777 under 000, where another user in the group (or anyone)
could connect and ask for recall over this home's store.

Contract:
  C1  ``_bind_server_socket(path)`` returns a bound, not-yet-listening
      AF_UNIX socket whose inode mode is exactly 0700, under a permissive
      umask (002) as well as a wide-open one (000), and a client connecting
      to it is refused (not listening yet). The cell must use a
      permissive umask to discriminate: under 022 the unfixed bind already
      yields 0755, which is not group-writable, so a cell run only under the
      default umask passes against the bug.
  C2  the helper does not change the process umask (the daemon has threads
      writing files by the time it binds; a process-wide umask swap would
      race them).
  C3  ``main()`` binds through the helper and calls ``listen`` only after
      it, so no client can connect while the inode still carries the
      umask-derived mode.
  C4  if the chmod fails, the helper re-raises, closes the socket and
      removes the inode it bound (main() never marks it as bound on that
      path, so cleanup() would not remove it).
  C5  a second instance that loses the bind race (EADDRINUSE) raises and
      leaves the winner's socket in place and connectable (Zephyr's cell).
"""

from __future__ import annotations

import ast
import errno
import importlib.util
import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DAEMON_PY_PATH = REPO_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-surface-daemon.py"

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")


def _load_daemon_module():
    spec = importlib.util.spec_from_file_location(
        "engram_surface_daemon_socket_mode_4943", str(DAEMON_PY_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def short_dir():
    # AF_UNIX paths are limited to ~104-108 bytes; pytest's tmp_path can be
    # longer than that, so bind under a short mkdtemp directory instead.
    d = tempfile.mkdtemp(prefix="e4943-")
    try:
        yield d
    finally:
        for name in os.listdir(d):
            os.unlink(os.path.join(d, name))
        os.rmdir(d)


@pytest.mark.parametrize("umask", [0o002, 0o000])
def test_c1_socket_is_owner_only_under_a_permissive_umask(short_dir, umask):
    mod = _load_daemon_module()
    path = os.path.join(short_dir, "recall-daemon.sock")
    old = os.umask(umask)
    try:
        server = mod._bind_server_socket(path)
    finally:
        os.umask(old)
    try:
        assert server.family == socket.AF_UNIX
        assert server.getsockname() == path
        st = os.stat(path)
        assert stat.S_ISSOCK(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o700, oct(stat.S_IMODE(st.st_mode))
        # Not yet listening: the caller listens only after the chmod, so a
        # client connecting now must be refused.
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with pytest.raises(ConnectionRefusedError):
                probe.connect(path)
        finally:
            probe.close()
    finally:
        server.close()


def test_c4_a_failed_chmod_reraises_closes_and_removes_the_inode(short_dir, monkeypatch):
    mod = _load_daemon_module()
    path = os.path.join(short_dir, "recall-daemon.sock")
    created = []
    real_socket = socket.socket

    def recording_socket(*a, **kw):
        s = real_socket(*a, **kw)
        created.append(s)
        return s

    def failing_chmod(p, mode):
        raise PermissionError(1, "chmod refused", p)

    monkeypatch.setattr(mod.socket, "socket", recording_socket)
    monkeypatch.setattr(mod.os, "chmod", failing_chmod)
    with pytest.raises(PermissionError):
        mod._bind_server_socket(path)
    assert len(created) == 1
    assert created[0].fileno() == -1, "the socket must be closed"
    assert not os.path.exists(path), "the bound inode must be removed"


def test_c2_helper_leaves_the_process_umask_unchanged(short_dir):
    mod = _load_daemon_module()
    path = os.path.join(short_dir, "recall-daemon.sock")
    old = os.umask(0o002)
    try:
        server = mod._bind_server_socket(path)
        server.close()
        assert os.umask(0o002) == 0o002
    finally:
        os.umask(old)


def _main_calls_in_order():
    """Names of the calls main() makes, in source order (attribute calls by
    attribute name, e.g. ``server.listen`` -> ``listen``)."""
    tree = ast.parse(DAEMON_PY_PATH.read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    calls = []
    for node in ast.walk(main):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            if name:
                calls.append((node.lineno, node.col_offset, name))
    return [name for _, _, name in sorted(calls)]


def test_c3_main_binds_through_the_helper_before_listen():
    calls = _main_calls_in_order()
    assert "_bind_server_socket" in calls, "main() must bind through _bind_server_socket"
    assert "bind" not in calls, "main() must not bind the socket itself"
    assert "listen" in calls
    assert calls.index("_bind_server_socket") < calls.index("listen")


def test_c5_a_losing_bind_leaves_the_winner_socket_alone(short_dir):
    """A second instance that loses the bind race must not remove the socket."""
    mod = _load_daemon_module()
    path = os.path.join(short_dir, "recall-daemon.sock")
    incumbent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    incumbent.bind(path)
    incumbent.listen(1)
    try:
        with pytest.raises(OSError) as ei:
            mod._bind_server_socket(path)
        assert ei.value.errno == errno.EADDRINUSE, ei.value
        assert os.path.exists(path), "a losing bind must not unlink the winner's inode"
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(path)
            conn, _ = incumbent.accept()
            conn.close()
        finally:
            probe.close()
    finally:
        incumbent.close()
        if os.path.exists(path):
            os.unlink(path)
