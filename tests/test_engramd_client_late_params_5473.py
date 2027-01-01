"""`engramd_client.write(..., late_params=...)` (#5473, part of #2652): a dict made after the connect and added to
`params` directly before the bytes go out.

The owner here is a small AF_UNIX server that records what it received, so "nothing was sent" is read from the
receiving side.
"""
from __future__ import annotations

import json
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

import engramd_client as ec

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs AF_UNIX")


class Peer:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="lp-"))
        self.path = self.dir / "s"
        self.received: list = []
        self.events: list = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(8)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b""
                try:
                    while b"\n" not in data:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    self.received.append(data)
                    self.events.append("received")
                    if data:
                        conn.sendall(b'{"status": "ok", "result": 1}\n')
                except OSError:
                    pass

    def close(self):
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def peer():
    p = Peer()
    yield p
    p.close()


def _write(peer, params, **kw):
    return ec.write("m", params, request_id="r-1", timeout=5.0, socket_path=peer.path, **kw)


def _settled(peer, n):
    for _ in range(500):
        if len(peer.received) >= n:
            return peer.received
        threading.Event().wait(0.01)
    return peer.received


def test_without_the_keyword_the_bytes_and_the_result_are_as_before(peer):
    params = {"b": 1, "a": "é"}
    first = _write(peer, params)
    second = _write(peer, params, late_params=None)
    wanted = (json.dumps({"contract_version": ec.CONTRACT_VERSION, "method": "m", "params": params,
                          "request_id": "r-1"}) + "\n").encode()
    assert first == second == ec.Ok(result=1, request_id="r-1")
    assert _settled(peer, 2) == [wanted, wanted]


def test_the_callable_runs_once_after_the_connect_and_before_the_bytes(peer, monkeypatch):
    events = peer.events
    real = socket.socket

    class Recording(real):
        def connect(self, *a):
            super().connect(*a)
            events.append("connected")

        def settimeout(self, value):
            events.append("armed")
            super().settimeout(value)

        def sendall(self, data, *a):
            if threading.current_thread() is threading.main_thread():
                events.append("send")
            return super().sendall(data, *a)

    monkeypatch.setattr(ec.socket, "socket", Recording)
    params = {"a": 1}

    def late():
        events.append("late")
        return {"block": {"x": None}}

    assert isinstance(_write(peer, params, late_params=late), ec.Ok)
    mine = [e for e in events if e in ("connected", "armed", "late", "send")]
    at = mine.index("late")
    assert mine.count("late") == 1 and mine[at - 1] == "armed" and mine[at + 1] == "send", mine
    assert "connected" in mine[:at], mine
    [sent] = _settled(peer, 1)
    assert json.loads(sent)["params"] == {"a": 1, "block": {"x": None}}
    assert params == {"a": 1}, "the caller's dict is not changed"


def test_no_owner_means_the_callable_never_runs(peer, tmp_path):
    ran = []
    answer = ec.write("m", {}, timeout=1.0, socket_path=peer.dir / "nothing",
                      late_params=lambda: ran.append(1) or {})
    assert isinstance(answer, ec.Unavailable) and answer.reason == "down" and ran == [], (answer, ran)


def test_a_bad_payload_is_refused_before_the_connect_and_the_callable(peer):
    ran = []
    answer = _write(peer, {"a": {1, 2}}, late_params=lambda: ran.append(1) or {})
    assert answer.reason == "request_not_serializable" and ran == [], (answer, ran)
    answer = _write(peer, {"a": "x" * ec.MAX_REQUEST_BYTES}, late_params=lambda: ran.append(1) or {})
    assert answer.reason == "request_too_large" and ran == [] and peer.received == [], (answer, ran)


def _raises():
    raise OSError("SENTINEL-secret")


BAD = [
    ("raises", _raises),
    ("not_a_dict", lambda: ["SENTINEL-secret"]),
    ("none", lambda: None),
    ("key_in_params", lambda: {"a": "SENTINEL-secret"}),
    ("key_not_text", lambda: {5: "SENTINEL-secret"}),
    ("not_serialisable", lambda: {"b": {"SENTINEL-secret"}}),
    ("nan", lambda: {"b": float("nan")}),
    ("too_large", lambda: {"b": "x" * ec.MAX_REQUEST_BYTES}),
]


@pytest.mark.parametrize("late", [f for _, f in BAD], ids=[n for n, _ in BAD])
def test_a_late_dict_that_cannot_go_out_sends_nothing(peer, late):
    answer = _write(peer, {"a": 1}, late_params=late)
    assert isinstance(answer, ec.Rejected) and answer.reason == "late_params_refused", answer
    assert answer.commit is None and answer.request_id == "r-1", answer
    assert "SENTINEL" not in repr(answer), answer
    assert _settled(peer, 1) == [b""]
