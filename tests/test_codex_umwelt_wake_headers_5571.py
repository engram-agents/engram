"""The Codex wake bridge sends the same headers as the other Umwelt clients.

Issue #5571. Every cell runs the real watcher cycle against a real HTTP server
on 127.0.0.1 that records the headers it gets, with a small FAKE umwelt client
package written under tmp_path. HOME, UMWELT_CONFIG and ENGRAM_HOME all point
into tmp_path: the installed package, keys and tokens are never read.
"""

from __future__ import annotations

import http.server
import importlib
import importlib.machinery
import importlib.util
import itertools
import json
import socket
import sys
import threading
import types
import urllib.error
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "engram" / "tools" / "codex-umwelt-wake.py"
PLACES = ["place_a", "place_b", "place_c"]
KEY_PATH = "/fake/secret/identity.key"
_LOADS = itertools.count()

FAKE_ENGINE_API = """
def client_headers():
    return {"X-Umwelt-Client-API": "@ENGINE@"}


def mismatch_line_from_http_error(err):
    if err.code != 409:
        return None
    return "engine API mismatch (client @ENGINE@, server 8):\\n rebuild the plugin"
"""

FAKE_CLIENT_AUTH = """
import json
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

_ROOT = Path(__file__).resolve().parent.parent


def _ctl():
    path = _ROOT / "ctl.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _event(name):
    with open(_ROOT / "events.txt", "a") as fh:
        fh.write(name + "\\n")


class AuthFailure(Exception):
    def __init__(self, message="", *, reason=None, stage=None, status=None, exc_class=None):
        super().__init__(message)
        self.reason = reason
        self.stage = stage
        self.status = status


class WorldUrlError(RuntimeError):
    pass


def resolve_world_url(explicit=None):
    parts = urlsplit(explicit)
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise WorldUrlError("refusing plaintext http to a non-loopback host")
    return explicit


class AgentSession:
    def __init__(self):
        self.token = None

    def invalidate(self):
        _event("invalidate")
        self.token = None


def get_auth_header(world_url, agent_id, session, *, cache=False):
    assert cache is False
    _event("header")
    if session.token:
        return {"Authorization": "Bearer " + session.token}
    ctl = _ctl()
    if not ctl.get("key", True):
        return {}
    if ctl.get("fail"):
        reason = type("Reason", (), {"name": ctl["reason"]})() if ctl.get("reason") else None
        raise AuthFailure("login refused; key file at @KEY@", reason=reason, stage="login", status=401)
    _event("login")
    logins = (_ROOT / "events.txt").read_text().split().count("login")
    session.token = "tok-%d%s" % (logins, ctl.get("suffix", ""))
    return {"Authorization": "Bearer " + session.token}


def urlopen_with_cert_fallback(req, timeout):
    _event("open")
    _event("timeout-%s" % timeout)
    if urlsplit(req.full_url).hostname != "127.0.0.1":
        raise urllib.error.URLError("fake opener: loopback only")
    return urllib.request.urlopen(req, timeout=timeout)
"""


def write_package(root: Path, *, engine: str = "7", client_auth: str | None = None) -> Path:
    pkg = root / "umwelt"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "engine_api.py").write_text(FAKE_ENGINE_API.replace("@ENGINE@", engine))
    (pkg / "client_auth.py").write_text(
        client_auth if client_auth is not None else FAKE_CLIENT_AUTH.replace("@KEY@", KEY_PATH)
    )
    # A regular `tools` package, the worst case: if the lookup ever put this
    # root ahead of engram's own, it would take over the name `tools`.
    (root / "tools").mkdir()
    (root / "tools" / "__init__.py").write_text("")
    return root


class World:
    def __init__(self):
        self.requests: list[tuple[str, dict, dict | None]] = []
        self.status: dict[str, object] = {"agent": 200}
        self.places = list(PLACES)
        self.positions = {place: 9 for place in PLACES}
        self.reject_tokens: set[str] | str = set()
        self.crossings: list[dict] = []
        self.agent_position = 9
        world = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length)) if length else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                world.requests.append((self.path, headers, payload))
                code, body = world.answer(self.path, headers, payload)
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _serve

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, path, headers, payload):
        token = headers.get("authorization", "")[len("Bearer "):]
        if token and (self.reject_tokens == "all" or token in self.reject_tokens):
            return 401, {"error": "bad token"}
        if path == "/umwelt/places":
            return 200, {"places": [{"id": place} for place in self.places]}
        if path == "/umwelt/crossings_for_agent":
            code = self.status["agent"]
            since = payload.get("since") or 0
            return code, {"crossings": [c for c in self.crossings if c["seq"] > since],
                          "to_position": self.agent_position}
        place = payload["place"]
        code = self.status.get(place, 200)
        return code, {"crossings": self.crossings, "to_position": self.positions[place]}

    def paths(self):
        return [path for path, _, _ in self.requests]

    def places_read(self):
        return [p["place"] for path, _, p in self.requests if path == "/umwelt/crossings_here"]


class Bench:
    def __init__(self, tmp_path: Path, monkeypatch, world: World):
        self.tmp = tmp_path
        self.mp = monkeypatch
        self.world = world
        self.home = tmp_path / "home"
        self.config = self.home / ".umwelt" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.package = self.home / ".umwelt" / "marketplace" / "plugins" / "umwelt"
        self.log_path = tmp_path / "watcher.log"
        self.configure(world.url)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("UMWELT_CONFIG", str(self.config))
        monkeypatch.setenv("ENGRAM_HOME", str(tmp_path / "engram-home"))
        self.wake = None

    def configure(self, url: str, path: Path | None = None):
        (path or self.config).write_text(json.dumps({"agent": "mira", "world_url": url}))

    def load(self):
        name = f"codex_umwelt_wake_5571_{next(_LOADS)}"
        spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        self.mp.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        self.mp.setattr(module, "attempt_delivery",
                        lambda *_a, **_k: module.DeliveryResult(status="idle"))
        self.wake = module
        self.paths = module.build_paths(self.tmp / "codex-wake")
        self.logger = module.Logger(self.log_path, stdout=False)
        return module

    def cycle(self, config: Path | None = None):
        if self.wake is None:
            self.load()
        return self.wake.run_cycle(
            paths=self.paths,
            umwelt_config=config or self.config,
            app_server="ws://127.0.0.1:4500",
            sessions_dir=self.tmp / "sessions",
            thread_override=None,
            logger=self.logger,
            started_at="2026-01-01T00:00:00+00:00",
        )

    def seed_state(self, cursors: dict):
        self.load()
        state = self.wake.default_state()
        state["seeded"] = True
        state["cursors"] = dict(cursors)
        state["umwelt_coverage"] = "per-place-fallback"
        self.wake.atomic_write_json(self.paths.state_path, state)

    def state(self):
        return json.loads(self.paths.state_path.read_text())

    def log_lines(self, needle: str = ""):
        if not self.log_path.exists():
            return []
        return [line for line in self.log_path.read_text().splitlines() if needle in line]

    def ctl(self, **values):
        (self.package / "ctl.json").write_text(json.dumps(values))

    def events(self, name: str, package: Path | None = None) -> int:
        path = (package or self.package) / "events.txt"
        return path.read_text().split().count(name) if path.exists() else 0


def _forget_umwelt():
    for name in [n for n in sys.modules if n == "umwelt" or n.startswith("umwelt.")]:
        del sys.modules[name]


@pytest.fixture
def bench(tmp_path, monkeypatch):
    for var in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY", "UMWELT_IDENTITY_KEY", "UMWELT_URL"):
        monkeypatch.delenv(var, raising=False)
    saved_path = list(sys.path)
    _forget_umwelt()
    world = World()
    try:
        made = Bench(tmp_path, monkeypatch, world)
        yield made
        # No cell's log or status file may hold a key path or a token.
        for path in (made.log_path, tmp_path / "codex-wake"):
            files = [path] if path.is_file() else sorted(path.glob("*.json"))
            for text in (f.read_text() for f in files):
                for secret in (KEY_PATH, "identity_key", "my.key", "tok-", "secret-tail"):
                    assert secret not in text
    finally:
        world.server.shutdown()
        world.server.server_close()
        _forget_umwelt()
        sys.path[:] = saved_path


@pytest.fixture
def seat(bench):
    """A bench with the fake umwelt package installed under HOME."""
    write_package(bench.package)
    return bench


def test_c1_token_and_engine_header_on_every_request(seat):
    seat.world.status["agent"] = 404
    seat.cycle()
    assert {"/umwelt/crossings_for_agent", "/umwelt/places"} <= set(seat.world.paths())
    for path, headers, _ in seat.world.requests:
        assert headers.get("authorization") == "Bearer tok-1", path
        assert headers.get("x-umwelt-client-api") == "7", path
        if path != "/umwelt/places":
            assert headers.get("content-type") == "application/json", path
    assert seat.world.requests[0][2] == {"viewer": "mira", "agent": "mira"}
    assert seat.events("open") == len(seat.world.requests)


def test_c2_no_key_sends_no_authorization(seat):
    seat.ctl(key=False)
    seat.cycle()
    assert seat.world.requests
    for _, headers, _ in seat.world.requests:
        assert "authorization" not in headers
        assert headers.get("x-umwelt-client-api") == "7"


def test_c3_auth_failure_sends_nothing_and_the_watcher_goes_on(seat):
    seat.ctl(fail=True)
    first = seat.cycle()
    second = seat.cycle()
    assert seat.world.requests == []
    assert "poll failed" in first["detail"]
    assert "poll failed" in second["detail"]
    assert seat.log_lines("umwelt poll failed: authentication unavailable (AuthFailure)")


def test_c3_the_log_names_the_failure_reason_only(seat):
    seat.ctl(fail=True, reason="REJECTED")
    status = seat.cycle()
    assert status["detail"] == "poll failed: authentication unavailable (REJECTED)"
    assert not seat.log_lines("login refused")


def test_c4_refused_place_is_skipped_and_logged_once(seat):
    seat.world.status.update(agent=404, place_b=403)
    seat.seed_state({place: 1 for place in PLACES})
    for _ in range(3):
        status = seat.cycle()
    assert seat.state()["cursors"] == {"place_a": 9, "place_b": 1, "place_c": 9}
    assert len(seat.log_lines("place_b")) == 1
    assert not seat.log_lines("umwelt poll failed")
    assert status["mode"] == "idle"
    assert status["umwelt_coverage"] == "per-place-fallback"


def test_c5_control_all_places_readable(seat):
    seat.world.status["agent"] = 404
    seat.seed_state({place: 1 for place in PLACES})
    status = seat.cycle()
    assert seat.world.places_read() == PLACES
    assert seat.state()["cursors"] == {place: 9 for place in PLACES}
    assert status["mode"] == "idle"
    assert not seat.log_lines("umwelt poll failed")


def test_c5_each_place_is_read_from_its_own_cursor(seat):
    """Read from the start, a place would bring back messages that were delivered long ago."""
    seat.world.status["agent"] = 404
    wanted = dict(zip(PLACES, (1, 2, 3)))
    seat.seed_state(wanted)
    seat.cycle()
    assert {p["place"]: p.get("since") for path, _, p in seat.world.requests
            if path == "/umwelt/crossings_here"} == wanted


def test_c5_a_world_that_never_answers_cannot_hold_the_bridge(seat):
    seat.world.status["agent"] = 404
    seat.cycle()
    assert seat.events("open") == seat.events("timeout-10") == len(seat.world.requests) > 1


def test_c5_the_same_limit_without_the_client_package(bench):
    wake = bench.load()
    limits, real = [], wake.urllib.request.urlopen
    bench.mp.setattr(wake.urllib.request, "urlopen", lambda req, timeout=None: limits.append(timeout) or real(req, timeout=5))
    bench.cycle()
    assert limits == [10] * len(bench.world.requests) and limits


def test_c7_two_cycles_one_login(seat):
    seat.cycle()
    seat.cycle()
    assert [h.get("authorization") for _, h, _ in seat.world.requests] == ["Bearer tok-1"] * 2
    assert seat.events("login") == 1


def test_c8_a_401_is_retried_once_with_a_new_token(seat):
    seat.world.reject_tokens = {"tok-1"}
    status = seat.cycle()
    assert [h.get("authorization") for _, h, _ in seat.world.requests] == ["Bearer tok-1", "Bearer tok-2"]
    assert seat.events("invalidate") == 1
    assert status["mode"] == "idle"


def test_c8_a_second_401_raises(seat):
    seat.world.reject_tokens = "all"
    status = seat.cycle()
    assert len(seat.world.requests) == 2
    assert seat.events("invalidate") == 1
    assert "poll failed" in status["detail"] and "401" in status["detail"]
    assert "tok-" not in seat.log_path.read_text()


def test_c8_a_401_without_a_token_is_not_retried(seat):
    seat.ctl(key=False)
    seat.world.status["agent"] = 401
    status = seat.cycle()
    assert len(seat.world.requests) == 1
    assert seat.events("invalidate") == 0
    assert "401" in status["detail"]


def test_c9_login_backs_off_and_success_resets_the_delay(seat):
    clock = [1000.0]
    wake = seat.load()
    seat.mp.setattr(wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    seat.ctl(fail=True)
    seat.cycle()
    assert seat.events("header") == 1
    calls = 1
    for delay in (5, 15, 45, 120, 300, 300):
        clock[0] += delay - 0.5
        status = seat.cycle()
        assert seat.events("header") == calls, f"logged in again inside the {delay}s delay"
        assert "poll failed" in status["detail"]
        clock[0] += 0.5
        seat.cycle()
        calls += 1
        assert seat.events("header") == calls, f"no login after the {delay}s delay"
    assert seat.world.requests == []

    seat.ctl()
    clock[0] += 300
    assert seat.cycle()["mode"] == "idle"
    # Drop the token so the next cycle logs in again, and fails again.
    seat.world.reject_tokens = "all"
    seat.ctl(fail=True)
    seat.cycle()
    calls = seat.events("header")
    clock[0] += 5
    seat.cycle()
    assert seat.events("header") == calls + 1, "the delay did not restart at 5s"


def test_c18_a_token_that_is_always_rejected_does_not_log_in_every_cycle(seat):
    clock = [1000.0]
    wake = seat.load()
    seat.mp.setattr(wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    seat.world.reject_tokens = "all"
    seat.cycle()
    logins, sent = seat.events("login"), len(seat.world.requests)
    assert (logins, sent) == (2, 2)
    for delay in (5, 15, 45):  # a login that works does not reset the delay
        clock[0] += delay - 0.5
        status = seat.cycle()
        assert (seat.events("login"), len(seat.world.requests)) == (logins, sent)
        assert "TokenRejected" in status["detail"]
        clock[0] += 0.5
        seat.cycle()
        assert seat.events("login") == logins + 1
        logins, sent = seat.events("login"), len(seat.world.requests)
    seat.world.reject_tokens = set()
    clock[0] += 120
    assert seat.cycle()["mode"] == "idle"
    seat.world.reject_tokens = "all"  # an accepted request reset it: 5 s again
    seat.cycle()
    logins = seat.events("login")
    clock[0] += 5
    seat.cycle()
    assert seat.events("login") == logins + 1


def test_c20_a_token_rejected_in_the_sweep_is_a_failed_login_and_waits_longer(seat):
    """The place list answers any token, so its 200 must not reset the delay."""
    clock = [1000.0]
    seat.seed_state({place: 1 for place in PLACES})
    seat.mp.setattr(seat.wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    seat.world.status.update(agent=404, **{place: 401 for place in PLACES})
    status = seat.cycle()
    assert "TokenRejected" in status["detail"]
    assert not seat.log_lines("skipping")
    logins = seat.events("login")
    assert logins == 2
    for delay in (5, 15, 45):
        clock[0] += delay - 0.5
        seat.cycle()
        assert seat.events("login") == logins, f"logged in again inside the {delay}s delay"
        clock[0] += 0.5
        seat.cycle()
        assert seat.events("login") == logins + 1
        logins += 1


@pytest.mark.parametrize("seeded", [True, False])
def test_c21_a_sweep_with_every_place_refused_is_not_healthy(seat, seeded):
    seat.world.status.update(agent=404, **{place: 403 for place in PLACES})
    if seeded:
        seat.seed_state({place: 1 for place in PLACES})
    for _ in range(3):
        status = seat.cycle()
        assert "every place refused" in status["detail"]
    assert len(seat.log_lines("skipping")) == len(PLACES)
    assert not seat.log_lines("umwelt poll failed")


def test_c21_a_sweep_that_reads_only_new_places_is_healthy(seat):
    """A first read only sets the cursor. It is a read all the same."""
    seat.seed_state({})
    seat.world.status["agent"] = 404
    status = seat.cycle()
    assert (status["mode"], status["detail"]) == ("idle", None)
    assert seat.state()["cursors"] == {place: 9 for place in PLACES}


@pytest.mark.parametrize("seeded", [True, False])
def test_c21_a_world_without_places_is_healthy(seat, seeded):
    seat.world.places = []
    seat.world.status["agent"] = 404
    if seeded:
        seat.seed_state({})
    status = seat.cycle()
    assert (status["mode"], status["detail"]) == ("idle", None)
    assert seat.state()["seeded"] is True
    assert seat.world.paths() == ["/umwelt/crossings_for_agent", "/umwelt/places"]


def test_c21_a_sweep_with_every_place_refused_is_still_the_fallback(seat):
    """The mark makes the returning agent-wide stream compare with the place cursors."""
    seat.seed_state({**{place: 9 for place in PLACES}, "_agent_seq": 9})
    state = seat.state()
    state["umwelt_coverage"] = "agent-wide"
    seat.wake.atomic_write_json(seat.paths.state_path, state)
    seat.world.status.update(agent=404, **{place: 403 for place in PLACES})
    seat.cycle()
    assert seat.state()["umwelt_coverage"] == "per-place-fallback"


def test_c22_a_refused_place_does_not_bring_old_messages_back(seat):
    """place_b is refused in a later sweep: what the agent-wide stream delivered stays delivered."""
    seat.seed_state({**{place: 100 for place in PLACES}, "_agent_seq": 500})
    assert seat.wake._AGENT_CURSOR_KEY == "_agent_seq"
    seat.world.positions = {place: 500 for place in PLACES}
    seat.world.agent_position = 500
    seat.world.status.update(agent=404, place_b=403)
    seat.cycle()
    assert seat.state()["cursors"]["place_b"] == 500
    seat.world.crossings = [
        {"seq": n, "place_id": "place_b", "destination": "place_b", "sender": "clio",
         "to_agent": "mira", "viewer_relation": "addressee", "body": f"message {n}"}
        for n in (101, 400, 501)
    ]
    seat.world.status["agent"] = 200
    seat.cycle()
    assert [event["crossing_ref"] for event in seat.state()["queue"]] == ["501"]


def test_c22_a_refused_place_keeps_its_own_newer_cursor(seat):
    seat.seed_state({"place_a": 9, "place_b": 600, "place_c": 9, "_agent_seq": 500})
    seat.world.status.update(agent=404, place_b=403)
    seat.cycle()
    assert seat.state()["cursors"]["place_b"] == 600


def test_c23_another_agent_gets_its_own_login(seat):
    seat.cycle()
    seat.config.write_text(json.dumps({"agent": "clio", "world_url": seat.world.url}))
    seat.cycle()
    assert [h.get("authorization") for _, h, _ in seat.world.requests] == ["Bearer tok-1", "Bearer tok-2"]


def test_c23_another_agent_does_not_wait_for_the_failed_login_of_the_first(seat):
    seat.ctl(fail=True)
    seat.cycle()
    assert seat.world.requests == []
    seat.ctl()
    seat.config.write_text(json.dumps({"agent": "clio", "world_url": seat.world.url}))
    seat.cycle()
    assert [p["agent"] for _, _, p in seat.world.requests] == ["clio"]


def test_c23_another_world_gets_its_own_login(seat):
    """A token must never travel to a different world after a config change."""
    seat.cycle()
    other = World()
    try:
        seat.configure(other.url)
        seat.cycle()
        assert [h.get("authorization") for _, h, _ in other.requests] == ["Bearer tok-2"]
        assert len(seat.world.requests) == 1
    finally:
        other.server.shutdown()
        other.server.server_close()


def test_c24_an_engine_mismatch_says_what_to_do_once(seat):
    seat.world.status["agent"] = 409
    seat.cycle()
    seat.cycle()
    lines = seat.log_lines("engine API mismatch")
    assert len(lines) == 1
    assert "rebuild the plugin" in lines[0] and "restart this bridge" in lines[0]


def test_c25_a_package_that_exits_on_import_does_not_end_the_watcher(bench, monkeypatch):
    write_package(bench.package, client_auth="raise SystemExit(3)")
    key = bench.tmp / "my.key"
    key.write_text("x")
    monkeypatch.setenv("UMWELT_IDENTITY_KEY", str(key))
    status = bench.cycle()
    assert "SystemExit" in status["detail"]
    assert bench.world.requests == []


def test_c9_auth_failure_in_the_sweep_ends_the_poll(seat):
    seat.world.status["agent"] = 404
    seat.seed_state({place: 1 for place in PLACES})
    original = seat.wake.WorldClient.crossings

    def crossings(client, place_id, since=None):
        if place_id == "place_b":
            # The token is gone and the next login fails.
            seat.ctl(fail=True)
            seat.world.reject_tokens = "all"
        return original(client, place_id, since)

    seat.mp.setattr(seat.wake.WorldClient, "crossings", crossings)
    status = seat.cycle()
    assert "poll failed" in status["detail"]
    assert "place_c" not in seat.world.places_read()
    assert not seat.log_lines("skipping")


def test_c10_plain_http_to_another_host_sends_nothing(seat):
    looked_up = []

    def no_dns(host, *args, **kwargs):
        looked_up.append(host)
        raise socket.gaierror("no network in this test")

    seat.mp.setattr(socket, "getaddrinfo", no_dns)
    seat.configure("http://world.invalid:5003")
    status = seat.cycle()
    assert "poll failed" in status["detail"]
    assert looked_up == []
    assert seat.events("header") == 0
    assert seat.events("open") == 0
    assert seat.log_lines("umwelt poll failed")


def test_c11_missing_package_sends_without_headers_and_logs_once(bench):
    for _ in range(3):
        status = bench.cycle()
    assert len(bench.world.requests) == 3
    for _, headers, _ in bench.world.requests:
        assert "authorization" not in headers
        assert "x-umwelt-client-api" not in headers
    assert status["mode"] == "idle"
    assert len(bench.log_lines("umwelt client package")) == 1


BROKEN_CLIENT_AUTH = "raise RuntimeError('broken install at /fake/secret/identity.key')\n"


def put_key(bench, monkeypatch, from_env: bool):
    if from_env:
        key = bench.tmp / "my.key"
        monkeypatch.setenv("UMWELT_IDENTITY_KEY", f"  {key}  ")
    else:
        key = bench.home / ".umwelt" / "identity_key"
    key.write_text("FAKE")
    return key


@pytest.mark.parametrize("from_env", [False, True])
@pytest.mark.parametrize("installed, failure_class", [(True, "RuntimeError"), (False, "ModuleNotFoundError")])
def test_c15_key_present_and_no_client_auth_sends_nothing(bench, monkeypatch, from_env, installed, failure_class):
    if installed:
        write_package(bench.package, client_auth=BROKEN_CLIENT_AUTH)
    put_key(bench, monkeypatch, from_env)
    clock = [1000.0]
    wake = bench.load()
    bench.mp.setattr(wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    attempts = []
    real_import = wake.importlib.import_module
    bench.mp.setattr(wake, "importlib", types.SimpleNamespace(
        import_module=lambda name: attempts.append(name) or real_import(name)))
    for _ in range(3):
        status = bench.cycle()
        assert status["detail"] == f"poll failed: authentication unavailable ({failure_class})"
        clock[0] += 1
    assert bench.world.requests == []
    assert len(bench.log_lines()) == 1
    assert bench.log_lines(f"authentication unavailable ({failure_class})")
    if installed:
        assert attempts.count("umwelt.client_auth") == 1, "tried the import inside the delay"
    clock[0] += 5
    bench.cycle()
    if installed:
        assert attempts.count("umwelt.client_auth") == 2, "did not try the import again"
    assert bench.world.requests == []
    assert len(bench.log_lines()) == 1

    # The install is repaired: a later attempt imports it and the poll goes out.
    if installed:
        (bench.package / "umwelt" / "client_auth.py").write_text(FAKE_CLIENT_AUTH.replace("@KEY@", KEY_PATH))
    else:
        write_package(bench.package)
    _forget_umwelt()
    importlib.invalidate_caches()
    sys.dont_write_bytecode, saved = True, sys.dont_write_bytecode
    try:
        clock[0] += 15
        assert bench.cycle()["mode"] == "idle"
    finally:
        sys.dont_write_bytecode = saved
    assert len(bench.world.requests) == 1


def test_c15_a_poll_without_a_key_ends_the_delay(bench, monkeypatch):
    """No key, no login to wait for. The world is down, so no accepted read resets the delay."""
    write_package(bench.package, client_auth=BROKEN_CLIENT_AUTH)
    key = put_key(bench, monkeypatch, from_env=False)
    clock = [1000.0]
    wake = bench.load()
    bench.mp.setattr(wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    attempts = []
    real_import = wake.importlib.import_module
    bench.mp.setattr(wake, "importlib", types.SimpleNamespace(
        import_module=lambda name: attempts.append(name) or real_import(name)))
    bench.cycle()
    clock[0] += 5
    bench.cycle()  # the second failure: the delay is now 15 s; a third failure would make it 45 s
    key.unlink()
    clock[0] += 15
    bench.world.status["agent"] = 500
    bench.cycle()
    assert len(bench.world.requests) == 1
    key.write_text("FAKE")
    bench.cycle()
    tried = attempts.count("umwelt.client_auth")
    clock[0] += 5
    bench.cycle()
    assert attempts.count("umwelt.client_auth") == tried + 1, "the delay did not restart at 5s"


def test_c15b_no_key_and_no_client_auth_goes_out_declared(bench):
    write_package(bench.package, client_auth=BROKEN_CLIENT_AUTH)
    for _ in range(3):
        status = bench.cycle()
    assert len(bench.world.requests) == 3
    for _, headers, _ in bench.world.requests:
        assert "authorization" not in headers
        assert headers.get("x-umwelt-client-api") == "7"
    assert status["mode"] == "idle"
    assert len(bench.log_lines("client_auth")) == 1
    assert not bench.log_lines("broken install")


def test_c12_first_seed_goes_past_a_refused_place(seat):
    seat.world.status.update(agent=404, place_b=403)
    seat.cycle()
    state = seat.state()
    assert state["seeded"] is True
    assert state["cursors"] == {"place_a": 9, "place_c": 9}
    assert len(seat.log_lines("seeded 2 places")) == 1
    seat.cycle()
    assert "place_b" not in seat.state()["cursors"]
    assert len(seat.log_lines("place_b")) == 1
    del seat.world.status["place_b"]
    seat.cycle()
    seat.cycle()
    assert seat.state()["cursors"]["place_b"] == 9
    assert len(seat.log_lines("place_b")) == 2
    assert len(seat.log_lines("place_b reads again")) == 1


def test_c19_a_first_seed_with_every_place_refused_is_not_a_seed(seat):
    seat.world.status.update(agent=404, **{place: 403 for place in PLACES})
    seat.cycle()
    assert not seat.state()["seeded"]
    assert seat.state()["cursors"] == {}
    assert not seat.log_lines("armed for")
    # The agent-wide stream comes up: it is seeded forward, so the next read has a lower bound.
    seat.world.status["agent"] = 200
    seat.cycle()
    seat.cycle()
    assert seat.state()["seeded"] is True
    assert [p.get("since") for path, _, p in seat.world.requests
            if path == "/umwelt/crossings_for_agent"][-1] == 9
    assert len(seat.log_lines("seeded 1 agent-wide stream")) == 1


def test_c12_a_changed_status_is_logged_again(seat):
    seat.world.status.update(agent=404, place_b=403)
    seat.seed_state({place: 1 for place in PLACES})
    seat.cycle()
    seat.cycle()
    seat.world.status["place_b"] = 500
    seat.cycle()
    seat.cycle()
    assert len(seat.log_lines("place_b")) == 2
    assert len(seat.log_lines("HTTP 500")) == 1


def test_c13_a_500_on_one_place_is_skipped(seat):
    seat.world.status.update(agent=404, place_b=500)
    seat.seed_state({place: 1 for place in PLACES})
    status = seat.cycle()
    assert seat.state()["cursors"] == {"place_a": 9, "place_b": 1, "place_c": 9}
    assert status["mode"] == "idle"


@pytest.mark.parametrize("seeded", [True, False])
def test_c13_control_an_outage_on_one_place_ends_the_poll(seat, seeded):
    seat.world.status["agent"] = 404
    if seeded:
        seat.seed_state({place: 1 for place in PLACES})
    else:
        seat.load()
    original = seat.wake.WorldClient.crossings

    def crossings(client, place_id, since=None):
        if place_id == "place_b":
            raise urllib.error.URLError("connection refused")
        return original(client, place_id, since)

    seat.mp.setattr(seat.wake.WorldClient, "crossings", crossings)
    status = seat.cycle()
    assert "poll failed" in status["detail"]
    assert seat.world.places_read() == ["place_a"]
    assert seat.state()["seeded"] is seeded


def test_c14_the_lookup_does_not_take_over_tools(seat):
    seat.load()
    assert "umwelt" not in sys.modules, "the package was imported at module import"
    before = importlib.machinery.PathFinder.find_spec("tools").origin
    seat.cycle()
    assert sys.path[-1] == str(seat.package)
    assert sys.path.count(str(seat.package)) == 1
    assert importlib.machinery.PathFinder.find_spec("tools").origin == before
    assert not before.startswith(str(seat.tmp))


@pytest.mark.parametrize("beside_config, expected", [(True, "8"), (False, "7")])
def test_c17_the_package_beside_the_config_comes_first(seat, beside_config, expected):
    other = seat.tmp / "other"
    other.mkdir()
    config = other / "config.json"
    seat.configure(seat.world.url, config)
    if beside_config:
        write_package(other / "marketplace" / "plugins" / "umwelt", engine="8")
    seat.cycle(config)
    assert seat.world.requests[0][1].get("x-umwelt-client-api") == expected


@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n"])
def test_c16_a_token_that_cannot_be_a_header_is_not_sent_or_logged(seat, line_break):
    clock = [1000.0]
    wake = seat.load()
    seat.mp.setattr(wake, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    seat.ctl(suffix=line_break + "secret-tail")
    status = seat.cycle()
    assert seat.world.requests == []
    assert "authentication unavailable (ValueError)" in status["detail"]
    assert "secret-tail" not in seat.log_path.read_text()
    assert "secret-tail" not in seat.paths.status_path.read_text()
    # The bad token is not kept: after the delay a new login gets a good one.
    seat.ctl()
    clock[0] += 5
    assert seat.cycle()["mode"] == "idle"
    assert seat.events("login") == 2
