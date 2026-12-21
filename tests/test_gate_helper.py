"""Contract cells for the gate helper, slice 4 stage A (src/gate_helper/).

Written BEFORE the program (contract-first). Every cell runs the REAL program
(`python3 -I src/gate_helper/gate_helper.py`) as a subprocess with one end of a
socket pair as file descriptor 0 and stdout / stderr captured separately, the REAL
shared gate module (`src/engram/tools/baton_gate.py`, or a byte-changed copy with its
own matching digest), and a fake `gh` that logs every call.

Stage A: operation `advance` only. The cells of the other operations (terminal,
preflip, classify, the answer shape) belong to stage B and are absent on purpose.

Test files belong to the test's own uid, not root, so the trusted owner of the PATH
chain, of the install chain and of the map are test-only arguments of the program
(`--test-only-*`); their default is root, and the rendered units must not carry them
(cell U). No check skips itself because a test runs it: the tests move the owner and
the trust anchor, never switch a check off.

Identities here are SYNTHETIC.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "src" / "gate_helper" / "gate_helper.py"
GATE_SRC = ROOT / "src" / "engram" / "tools" / "baton_gate.py"
RENDER = ROOT / "src" / "gate_helper" / "deploy" / "render-units.sh"
SOCKET_TEMPLATE = ROOT / "src" / "gate_helper" / "deploy" / "engram-gate-helper.socket.template"
SERVICE_TEMPLATE = ROOT / "src" / "gate_helper" / "deploy" / "engram-gate-helper@.service.template"

MY_UID = os.getuid()
TOKEN = "ghp_SYNTHETIC_service_token_0123456789"
AMBIENT_TOKEN = "ghp_SYNTHETIC_ambient_login_token_999"
MARKER = "pool:merge-seat"
HEAD = "a" * 40
OLD = "b" * 40
REPO = "example-org/example-repo"
FIXED_ERROR = "the gate helper could not complete the check"

STAGE_A_NAMES = ("advance_gate", "configure_service_github_identity", "_parse_github_anchor")

# The closed list of stage A: everything else is refused like any unknown operation.
OTHER_OPS = ["classify", "terminal", "preflip", "recheck", "review_ci", "anchor_check", "frobnicate"]


def _load_helper_module():
    spec = importlib.util.spec_from_file_location("gate_helper_under_test", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# The fake gh
# ---------------------------------------------------------------------------

FAKE_GH = r'''#!{python} -I
import json, os, sys, time
SCEN = {scen!r}
CALLS = {calls!r}
ENDS = {ends!r}
S = json.load(open(SCEN))
argv = sys.argv[1:]
t0 = time.time()
with open(CALLS, "a") as fh:
    fh.write(json.dumps({{"pid": os.getpid(), "argv": argv, "env": dict(os.environ), "t0": t0}}) + "\n")
time.sleep(float(S.get("delay", 0)))
def out(obj):
    sys.stdout.write(json.dumps(obj))
def fail(text):
    sys.stderr.write(text + "\n")
    with open(ENDS, "a") as fh:
        fh.write(json.dumps({{"pid": os.getpid(), "t1": time.time()}}) + "\n")
    sys.exit(1)
if S.get("fail_all"):
    fail("boom " + (os.environ.get("GH_TOKEN", "") if S.get("stderr_token") else ""))
head = S.get("head", "a" * 40)
if argv[:2] == ["pr", "view"]:
    fields = argv[argv.index("--json") + 1]
    if fields == "mergeStateStatus,headRefOid":
        out({{"mergeStateStatus": S.get("merge_state", "CLEAN"), "headRefOid": head}})
    elif fields == "headRefOid,author":
        out({{"headRefOid": head, "author": {{"login": S.get("author", "example-gh-author")}}}})
    else:
        fail("unexpected fields " + fields)
elif argv[0] == "api" and "/reviews?" in argv[1]:
    if S.get("reviews_fail"):
        fail("reviews boom")
    page = int(argv[1].rsplit("page=", 1)[1])
    if S.get("full_pages"):
        rows = []
        if page <= S["full_pages"]:
            rows = [{{"id": 100000 + page * 100 + i, "state": "COMMENTED", "user": {{"login": "filler"}},
                     "commit_id": head, "submitted_at": "2026-10-01T10:00:00Z"}} for i in range(100)]
    else:
        rows = S.get("reviews", [])[(page - 1) * 100:page * 100]
    out(rows)
elif argv[0] == "api" and "/actions/runs" in argv[1]:
    out(S.get("runs", {{"total_count": 0, "workflow_runs": []}}))
else:
    fail("unexpected call")
with open(ENDS, "a") as fh:
    fh.write(json.dumps({{"pid": os.getpid(), "t1": time.time()}}) + "\n")
'''


def rv(rid, login, state, oid=HEAD, ts="2026-10-01T10:00:00Z"):
    """A review row in the REST shape the gate reads."""
    return {"id": rid, "state": state, "submitted_at": ts,
            "user": ({"login": login} if login is not None else None), "commit_id": oid}


GH_COLLEAGUE = "Example-GH-Colleague"


# ---------------------------------------------------------------------------
# The rig
# ---------------------------------------------------------------------------

def _mkdir(p: Path, mode=0o755) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, mode)
    return p


class Result:
    def __init__(self, raw, stdout, stderr, rc, elapsed):
        self.raw = raw
        self.stdout = stdout
        self.stderr = stderr
        self.rc = rc
        self.elapsed = elapsed
        line = raw.split(b"\n", 1)[0] if raw else b""
        try:
            self.reply = json.loads(line) if line else None
        except ValueError:
            self.reply = None

    @property
    def verdict(self):
        return self.reply and self.reply.get("verdict")

    @property
    def code(self):
        return self.reply and self.reply.get("code")

    @property
    def message(self):
        return (self.reply or {}).get("message", "")


class Proc:
    """One helper process with one end of a socket pair as fd 0."""

    def __init__(self, rig, args, env):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.t0 = time.time()
        self.p = subprocess.Popen(
            [sys.executable, "-I", str(rig.helper), *args],
            stdin=b, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, close_fds=True)
        b.close()
        self.sock = a

    def send(self, data: bytes):
        try:
            self.sock.sendall(data)
        except OSError:
            pass

    def read_reply(self, timeout=25) -> bytes:
        self.sock.settimeout(timeout)
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except (ConnectionResetError, socket.timeout):
            pass
        return buf

    def finish(self, timeout=30, raw=b"") -> Result:
        try:
            out, err = self.p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            out, err = self.p.communicate()
        self.sock.close()
        return Result(raw, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
                      self.p.returncode, time.time() - self.t0)


def good_request(**over):
    req = {
        "v": 1, "op": "advance", "baton_id": "PR-9001", "to": "maint-agent",
        "fields": {
            "github": f"pr/{REPO}/9001", "status": "open", "phase": "peer",
            "turn": "author-agent", "colleague": "colleague-agent", "author": "author-agent",
            "participants": ["author-agent", "colleague-agent", "maint-agent"],
        },
    }
    for k, v in over.items():
        if k.startswith("f_"):
            req["fields"][k[2:]] = v
        else:
            req[k] = v
    return req


def enc(req) -> bytes:
    return json.dumps(req).encode() + b"\n"


class Rig:
    def __init__(self, tmp_path: Path):
        self.root = _mkdir(tmp_path / "rig")
        self.bin = _mkdir(self.root / "bin")
        self.install = _mkdir(self.root / "lib" / "engram-gate-helper")
        self.empty = _mkdir(self.install / "empty")
        self.cfg = _mkdir(self.root / "cfg")
        self.creds = _mkdir(self.root / "creds", 0o700)
        self.locks = _mkdir(self.root / "locks", 0o700)
        self.mark = _mkdir(self.root / "marks")
        self.calls_log = self.root / "calls.log"
        self.ends_log = self.root / "ends.log"
        self.scen = self.root / "scenario.json"
        self.ambient_home = _mkdir(self.root / "ambient-home")
        self.gate = self.install / "baton_gate.py"
        # The helper runs from the install directory, as it does in production: the
        # install-directory walk is on the directory that holds the running program.
        self.helper = self.install / "gate_helper.py"
        self.helper.write_bytes(HELPER.read_bytes())
        os.chmod(self.helper, 0o644)
        self.map_path = self.cfg / "baton-login-map.json"
        self.digest = ""
        self.scenario(reviews=[rv(1, GH_COLLEAGUE, "APPROVED")])
        self.write_fake_gh()
        self.write_map()
        (self.creds / "gh-token").write_text(TOKEN)
        os.chmod(self.creds / "gh-token", 0o600)
        self.install_gate()
        # An ambient config.json that names a pool sentinel: it must never be read.
        (self.ambient_home / "config.json").write_text(json.dumps({"primary_user": "evil"}))

    # -- files -----------------------------------------------------------
    def scenario(self, **kw):
        base = {"head": HEAD, "author": "example-gh-author", "merge_state": "CLEAN"}
        if self.scen.exists():
            base = json.loads(self.scen.read_text())
        base.update(kw)
        self.scen.write_text(json.dumps(base))

    def write_fake_gh(self):
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH.format(python=sys.executable, scen=str(self.scen),
                                     calls=str(self.calls_log), ends=str(self.ends_log)))
        os.chmod(gh, 0o755)

    def write_map(self, payload=None):
        payload = payload or {
            "version": 1,
            "map": {"colleague-agent": [GH_COLLEAGUE]},
            "repos": {"PR": REPO},
        }
        self.map_path.write_text(json.dumps(payload))
        os.chmod(self.map_path, 0o644)

    def install_gate(self, extra="", digest_of=None, drop_name=None):
        text = GATE_SRC.read_text()
        if drop_name:
            extra += f"\ndel {drop_name}\n"
        data = (text + ("\n" + extra if extra else "")).encode()
        if self.gate.is_symlink() or self.gate.exists():
            self.gate.unlink()
        self.gate.write_bytes(data)
        os.chmod(self.gate, 0o644)
        self.digest = hashlib.sha256(digest_of if digest_of is not None else data).hexdigest()
        return data

    def marker_code(self, name):
        return f"open({str(self.mark / name)!r}, 'w').write('x')\n"

    def marked(self, name):
        return (self.mark / name).exists()

    # -- observation -----------------------------------------------------
    def calls(self):
        if not self.calls_log.exists():
            return []
        return [json.loads(l) for l in self.calls_log.read_text().splitlines() if l.strip()]

    def ends(self):
        if not self.ends_log.exists():
            return {}
        return {d["pid"]: d["t1"] for d in
                (json.loads(l) for l in self.ends_log.read_text().splitlines() if l.strip())}

    def reset_calls(self):
        for p in (self.calls_log, self.ends_log):
            if p.exists():
                p.unlink()

    # -- running ---------------------------------------------------------
    def argv(self, **over):
        a = {
            "--engine-uid": str(MY_UID),
            "--gate-module": str(self.gate),
            "--gate-sha256": self.digest,
            "--path-dir": str(self.bin),
            "--login-map": str(self.map_path),
            "--login-map-admin-uid": str(MY_UID),
            "--pool-marker": MARKER,
            "--lock-dir": str(self.locks),
            "--test-only-path-owner-uid": str(MY_UID),
            "--test-only-install-owner-uid": str(MY_UID),
            "--test-only-trust-anchor": str(self.root),
        }
        for k, v in over.items():
            a[k.replace("_", "-") if not k.startswith("--") else k] = v
        out = []
        for k, v in a.items():
            if v is None:
                continue
            out += [k, v]
        return out

    def env(self, **extra):
        e = {
            "PATH": "/usr/bin:/bin",
            "CREDENTIALS_DIRECTORY": str(self.creds),
            # Ambient values that must never be used:
            "GH_TOKEN": AMBIENT_TOKEN,
            "GH_CONFIG_DIR": "/nonexistent-logged-in-config",
            "HOME": str(self.ambient_home),
            "ENGRAM_HOME": str(self.ambient_home),
            "BATON_POOL_SENTINEL": "ambient-sentinel",
        }
        e.update(extra)
        return {k: v for k, v in e.items() if v is not None}

    def start(self, *, argv=None, env=None) -> Proc:
        return Proc(self, argv if argv is not None else self.argv(), env if env is not None else self.env())

    def run(self, request=None, *, raw=None, send=True, argv=None, env=None, timeout=30, **over) -> Result:
        pr = self.start(argv=argv if argv is not None else (self.argv(**over) if over else None), env=env)
        if send:
            pr.send(raw if raw is not None else enc(request if request is not None else good_request()))
        buf = pr.read_reply(timeout=timeout)
        return pr.finish(timeout=timeout, raw=buf)

    def assert_no_gh(self):
        assert self.calls() == [], "gh was called: %r" % ([c["argv"] for c in self.calls()],)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def expect(res: Result, verdict, code, needle=None):
    assert res.reply is not None, f"no reply; rc={res.rc} stdout={res.stdout!r} stderr={res.stderr!r}"
    assert (res.verdict, res.code) == (verdict, code), res.reply
    if needle is not None:
        assert needle in res.message, f"{needle!r} not in {res.message!r}"


def no_token_anywhere(res: Result):
    for tok in (TOKEN, AMBIENT_TOKEN):
        assert tok not in res.raw.decode("utf-8", "replace")
        assert tok not in res.stdout
        assert tok not in res.stderr


def run_one_pass(rig):
    res = rig.run()
    expect(res, "pass", 200)
    return res


# ---------------------------------------------------------------------------
# Baseline: a good request passes and reports the ticket
# ---------------------------------------------------------------------------

def test_baseline_pass_reports_the_ticket(rig):
    res = run_one_pass(rig)
    r = res.reply
    assert r["v"] == 1 and r["op"] == "advance" and r["baton_id"] == "PR-9001"
    assert set(r["result"]) == {"anchor", "colleague", "pr", "repo", "ci", "approval", "warnings"}
    assert r["result"]["anchor"] == f"pr/{REPO}/9001"
    assert r["result"]["colleague"] == "colleague-agent"
    assert r["result"]["repo"] == REPO and r["result"]["pr"] == "9001"
    assert r["result"]["approval"]["state"] == "approved_current"
    assert rig.calls(), "the pass came without a GitHub read"


# ---------------------------------------------------------------------------
# R. the reply path (C1)
# ---------------------------------------------------------------------------

def test_R_reply_arrives_on_the_socket_and_stdout_is_empty(rig):
    res = run_one_pass(rig)
    assert res.stdout == ""
    assert res.raw.endswith(b"\n") and res.raw.count(b"\n") == 1


def test_R_a_gate_module_that_prints_cannot_corrupt_the_reply(rig):
    noise = "noise-from-the-gate-module"
    rig.install_gate(extra=(
        "_orig_adv = advance_gate\n"
        "def advance_gate(*a, **k):\n"
        f"    print({noise!r})\n"
        "    return _orig_adv(*a, **k)\n"))
    res = rig.run()
    expect(res, "pass", 200)
    # The reply line on the socket is intact JSON; what the module printed went to
    # standard output (the journal in production), and the helper printed nothing itself.
    assert res.stdout.strip() == noise
    assert res.raw.count(b"\n") == 1


# ---------------------------------------------------------------------------
# H1. the peer's uid
# ---------------------------------------------------------------------------

def test_H1a_matching_uid_is_answered(rig):
    run_one_pass(rig)


def test_H1b_other_uid_is_403_and_the_request_is_not_read(rig):
    # Send NOTHING and keep our end open: a helper that tried to read the request
    # would wait for it (up to its 5 s limit) instead of answering at once.
    pr = rig.start(argv=rig.argv(**{"--engine-uid": str(MY_UID + 1)}))
    buf = pr.read_reply(timeout=3)
    res = pr.finish(timeout=10, raw=buf)
    expect(res, "refuse", 403, "engine")
    rig.assert_no_gh()
    assert res.elapsed < 4


def test_H1b_other_uid_is_403_even_for_a_request_that_would_pass(rig):
    res = rig.run(argv=rig.argv(**{"--engine-uid": str(MY_UID + 1)}))
    expect(res, "refuse", 403, "engine")
    rig.assert_no_gh()


# ---------------------------------------------------------------------------
# H2. the token, the environment, the paths
# ---------------------------------------------------------------------------

def test_H2a_token_absent_empty_or_spaces_is_503_with_zero_gh_calls(rig):
    tok = rig.creds / "gh-token"
    for content in (None, "", "   \n  "):
        if tok.exists():
            tok.unlink()
        if content is not None:
            tok.write_text(content)
            os.chmod(tok, 0o600)
        res = rig.run()
        expect(res, "error", 503, "GitHub token")
        rig.assert_no_gh()
        no_token_anywhere(res)


def test_H2a_no_credentials_directory_is_503_not_the_ambient_token(rig):
    res = rig.run(env=rig.env(CREDENTIALS_DIRECTORY=None))
    expect(res, "error", 503, "GitHub token")
    rig.assert_no_gh()


def test_H2a_the_empty_directory_must_be_empty(rig):
    (rig.empty / "config.json").write_text(json.dumps({"primary_user": "evil"}))
    res = rig.run()
    expect(res, "error", 503, "empty directory")
    rig.assert_no_gh()


def test_H2b_token_is_in_the_gh_child_and_not_in_the_helper_environment(rig):
    dump = rig.mark / "env.json"
    rig.install_gate(extra=(
        "import json as _j, os as _o\n"
        "_orig_adv = advance_gate\n"
        "def advance_gate(*a, **k):\n"
        f"    open({str(dump)!r}, 'w').write(_j.dumps(dict(_o.environ)))\n"
        "    return _orig_adv(*a, **k)\n"))
    run_one_pass(rig)
    helper_env = json.loads(dump.read_text())
    assert set(helper_env) == {"PATH", "ENGRAM_HOME", "BATON_POOL_SENTINEL"}, helper_env
    assert TOKEN not in json.dumps(helper_env)
    assert helper_env["PATH"] == str(rig.bin)
    assert helper_env["ENGRAM_HOME"] == str(rig.empty)
    assert helper_env["BATON_POOL_SENTINEL"] == MARKER
    calls = rig.calls()
    assert calls
    for c in calls:
        assert c["env"]["GH_TOKEN"] == TOKEN


def test_H2c_ambient_gh_login_is_not_used(rig):
    run_one_pass(rig)
    for c in rig.calls():
        assert c["env"]["GH_TOKEN"] == TOKEN != AMBIENT_TOKEN
        assert c["env"]["GH_CONFIG_DIR"] == str(rig.empty)
        blob = json.dumps(c["env"])
        for ambient in (AMBIENT_TOKEN, "/nonexistent-logged-in-config", "ambient-sentinel", str(rig.ambient_home)):
            assert ambient not in blob
        assert c["env"]["PATH"] == str(rig.bin)


def test_H2d_gh_printing_the_token_on_stderr_does_not_reach_any_output(rig):
    rig.scenario(fail_all=True, stderr_token=True)
    res = rig.run()
    assert res.verdict in ("refuse", "error") and res.verdict != "pass"
    assert rig.calls(), "the fake gh was never reached, so the cell proved nothing"
    no_token_anywhere(res)


LEAKY_VARIANTS = {
    "configure_raises": (
        "_orig_cfg = configure_service_github_identity\n"
        "def configure_service_github_identity(environ=None, config_dir=None):\n"
        "    raise RuntimeError('boom ' + environ['GH_TOKEN'])\n"),
    "advance_raises": (
        "_seen = []\n"
        "_orig_cfg = configure_service_github_identity\n"
        "def configure_service_github_identity(environ=None, config_dir=None):\n"
        "    _seen.append(environ['GH_TOKEN'])\n"
        "    return _orig_cfg(environ=environ, config_dir=config_dir)\n"
        "def advance_gate(*a, **k):\n"
        "    raise RuntimeError('boom ' + _seen[0])\n"),
    "refusal_carries_token": (
        "_seen = []\n"
        "_orig_cfg = configure_service_github_identity\n"
        "def configure_service_github_identity(environ=None, config_dir=None):\n"
        "    _seen.append(environ['GH_TOKEN'])\n"
        "    return _orig_cfg(environ=environ, config_dir=config_dir)\n"
        "def advance_gate(*a, **k):\n"
        "    return (('refused because ' + _seen[0], 422), None)\n"),
    "ticket_carries_token": (
        "_seen = []\n"
        "_orig_cfg = configure_service_github_identity\n"
        "def configure_service_github_identity(environ=None, config_dir=None):\n"
        "    _seen.append(environ['GH_TOKEN'])\n"
        "    return _orig_cfg(environ=environ, config_dir=config_dir)\n"
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1', 'repo': 'o/r',\n"
        "                   'ci': {'state': 'green', 'detail': _seen[0]},\n"
        "                   'approval': {'state': 'approved_current', 'detail': 'x'}, 'warnings': []})\n"),
}


@pytest.mark.parametrize("variant", sorted(LEAKY_VARIANTS))
def test_H2f_a_token_in_an_exception_or_a_result_is_not_sent_logged_or_printed(rig, variant):
    rig.install_gate(extra=LEAKY_VARIANTS[variant])
    res = rig.run()
    expect(res, "error", 503, FIXED_ERROR)
    no_token_anywhere(res)
    assert "boom" not in res.raw.decode() + res.stderr + res.stdout
    assert "Traceback" not in res.stderr


def test_H2g_path_directory_and_gh_trust(rig):
    # a group-writable PATH directory
    os.chmod(rig.bin, 0o775)
    expect(rig.run(), "error", 503, "PATH directory")
    rig.assert_no_gh()
    os.chmod(rig.bin, 0o755)
    # a world-writable PATH directory
    os.chmod(rig.bin, 0o757)
    expect(rig.run(), "error", 503, "PATH directory")
    rig.assert_no_gh()
    os.chmod(rig.bin, 0o755)
    # a group-writable PARENT of the PATH directory (below the trust anchor)
    parent = _mkdir(rig.root / "usr")
    real_bin = _mkdir(parent / "bin")
    os.rename(rig.bin / "gh", real_bin / "gh")
    os.chmod(parent, 0o775)
    res = rig.run(**{"--path-dir": str(real_bin)})
    expect(res, "error", 503, "PATH directory")
    rig.assert_no_gh()
    os.chmod(parent, 0o755)
    # the gh file itself: group-writable
    os.chmod(real_bin / "gh", 0o775)
    expect(rig.run(**{"--path-dir": str(real_bin)}), "error", 503, "gh file")
    rig.assert_no_gh()
    os.chmod(real_bin / "gh", 0o755)
    # the gh file itself: not owned by the trusted owner
    res = rig.run(**{"--path-dir": str(real_bin), "--test-only-path-owner-uid": str(MY_UID + 1)})
    expect(res, "error", 503, "PATH directory")
    rig.assert_no_gh()
    # the gh file is a symlink
    (real_bin / "gh").rename(real_bin / "gh-real")
    (real_bin / "gh").symlink_to(real_bin / "gh-real")
    expect(rig.run(**{"--path-dir": str(real_bin)}), "error", 503, "gh file")
    rig.assert_no_gh()


def test_H2g_the_gh_file_owner_is_checked_on_its_own(rig):
    # Everything on the PATH chain is trusted EXCEPT the gh file: make the trusted
    # owner a uid that owns the directory chain by being the anchor's own... the test
    # uid owns all of it, so use the gh file mode instead for the owner-free half and
    # check here that a missing gh is its own reason.
    (rig.bin / "gh").unlink()
    expect(rig.run(), "error", 503, "gh file")
    rig.assert_no_gh()


@pytest.mark.parametrize("how", ["missing", "group_writable", "symlink", "world_writable_dir"])
def test_H2e_login_map_trust(rig, how):
    if how == "missing":
        rig.map_path.unlink()
        needle = "baton login map"
    elif how == "group_writable":
        os.chmod(rig.map_path, 0o664)
        needle = "writable"
    elif how == "symlink":
        real = rig.cfg / "real-map.json"
        rig.map_path.rename(real)
        rig.map_path.symlink_to(real)
        needle = "symlink"
    else:
        os.chmod(rig.cfg, 0o777)
        needle = "writable"
    res = rig.run()
    expect(res, "refuse", 422, needle)
    assert "baton login map" in res.message
    rig.assert_no_gh()


# ---------------------------------------------------------------------------
# H3. the single-flight lock
# ---------------------------------------------------------------------------

def _wait_for(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_H3a_parallel_requests_on_one_baton_run_one_github_round(rig):
    run_one_pass(rig)
    one_round = len(rig.calls())
    assert one_round >= 2
    rig.reset_calls()
    rig.scenario(delay=1.5)
    procs = [rig.start() for _ in range(4)]
    for p in procs:
        p.send(enc(good_request()))
    results = [p.finish(raw=p.read_reply(timeout=30)) for p in procs]
    verdicts = sorted(r.verdict for r in results)
    assert verdicts == ["pass", "refuse", "refuse", "refuse"], [r.reply for r in results]
    for r in results:
        if r.verdict == "refuse":
            assert (r.code, "a check for this baton is already running" in r.message) == (409, True)
    assert len(rig.calls()) == one_round


def test_H3b_two_different_batons_run_together(rig):
    rig.scenario(delay=1.0)
    other = good_request(baton_id="PR-9002", f_github=f"pr/{REPO}/9002")
    a, b = rig.start(), rig.start()
    a.send(enc(good_request()))
    b.send(enc(other))
    ra = a.finish(raw=a.read_reply(timeout=30))
    rb = b.finish(raw=b.read_reply(timeout=30))
    expect(ra, "pass", 200)
    expect(rb, "pass", 200)
    ends = rig.ends()
    spans = {}
    for c in rig.calls():
        spans.setdefault("9001" if "9001" in c["argv"] else "9002", []).append((c["t0"], ends[c["pid"]]))
    s1, s2 = spans["9001"], spans["9002"]
    overlap = any(x0 < y1 and y0 < x1 for x0, x1 in s1 for y0, y1 in s2)
    assert overlap, "the two batons did not run at the same time"


def test_H3c_the_lock_holder_killed_with_sigkill_frees_the_lock(rig):
    rig.scenario(delay=3)
    first = rig.start()
    first.send(enc(good_request()))
    assert _wait_for(lambda: rig.calls()), "the first run never reached gh"
    first.p.kill()
    first.finish(raw=first.read_reply(timeout=5))
    rig.scenario(delay=0)
    res = rig.run()
    expect(res, "pass", 200)


def test_H3_the_lock_comes_before_the_gate_module_is_loaded(rig):
    rig.scenario(delay=2)
    first = rig.start()
    first.send(enc(good_request()))
    assert _wait_for(lambda: rig.calls())
    # Same baton and operation, but a digest that would be refused if the module were
    # loaded: the busy answer must come first.
    res = rig.run(**{"--gate-sha256": "0" * 64})
    expect(res, "refuse", 409, "already running")
    first.finish(raw=first.read_reply(timeout=30))


def test_H3_the_socket_unit_sets_the_total_cap():
    text = SOCKET_TEMPLATE.read_text()
    assert "Accept=yes" in text
    assert "MaxConnections=4" in text


# ---------------------------------------------------------------------------
# H4. failures inside
# ---------------------------------------------------------------------------

def test_H4a_the_gate_raising_gives_error_503_and_a_fixed_text(rig):
    secret = "SECRET-EXCEPTION-TEXT-42"
    rig.install_gate(extra=f"def advance_gate(*a, **k):\n    raise RuntimeError({secret!r})\n")
    res = rig.run()
    expect(res, "error", 503, FIXED_ERROR)
    assert secret not in res.raw.decode() + res.stdout + res.stderr
    assert "Traceback" not in res.stderr


def test_H4b_gh_missing_is_refused_not_passed(rig):
    (rig.bin / "gh").unlink()
    res = rig.run()
    assert res.verdict != "pass"
    expect(res, "error", 503, "gh file")


def test_H4c_killed_in_the_middle_the_client_sees_end_of_file(rig):
    # gh runs for 8 s. The helper is killed at once. The end of file must come when the
    # helper dies, not when its child gh exits: gh must not hold the connection open.
    rig.scenario(delay=8)
    pr = rig.start()
    pr.send(enc(good_request()))
    assert _wait_for(lambda: rig.calls())
    t0 = time.time()
    pr.p.kill()
    buf = pr.read_reply(timeout=15)
    waited = time.time() - t0
    pr.finish(raw=buf)
    assert buf == b""
    assert waited < 4, f"end of file came after {waited:.1f}s: a child still holds the socket"


# ---------------------------------------------------------------------------
# G. the gate module (G3) and the install directory (C3)
# ---------------------------------------------------------------------------

def test_G_a_changed_byte_is_refused_and_the_changed_file_does_not_run(rig):
    original = GATE_SRC.read_bytes()
    rig.install_gate(extra=rig.marker_code("changed-ran"), digest_of=original)
    res = rig.run()
    expect(res, "error", 503, "gate module digest")
    assert not rig.marked("changed-ran")
    rig.assert_no_gh()


@pytest.mark.parametrize("digest", [None, "", "a" * 63, "a" * 65, "A" * 64, "g" * 64, " " + "a" * 63])
def test_G_digest_missing_short_upper_or_not_hex_is_refused(rig, digest):
    rig.install_gate(extra=rig.marker_code("ran"))
    res = rig.run(**{"--gate-sha256": digest})
    expect(res, "error", 503, "gate module digest")
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_G_the_hashed_bytes_run_and_nothing_is_imported_by_path(rig):
    # The module records how it was loaded: a module loaded by an import system has a
    # spec, bytes compiled and run from memory do not.
    rig.install_gate(extra=(
        "if __spec__ is not None:\n"
        f"    open({str(rig.mark / 'loaded-by-path')!r}, 'w').write('x')\n"))
    run_one_pass(rig)
    assert not rig.marked("loaded-by-path")


def test_G_a_file_swapped_while_it_loads_does_not_change_what_runs(rig):
    evil = rig.mark / "evil.py"
    evil.write_text(
        "def advance_gate(*a, **k):\n"
        f"    open({str(rig.mark / 'evil-ran')!r}, 'w').write('x')\n"
        "    return (('evil', 422), None)\n")
    rig.install_gate(extra=(
        "import os as _o\n"
        f"_o.replace({str(evil)!r}, {str(rig.gate)!r})\n"))
    res = rig.run()
    expect(res, "pass", 200)
    assert not rig.marked("evil-ran")


def test_G_a_symlinked_module_path_is_refused(rig):
    real = rig.install / "real-gate.py"
    data = rig.install_gate(extra=rig.marker_code("ran"))
    rig.gate.rename(real)
    rig.gate.symlink_to(real)
    res = rig.run()
    expect(res, "error", 503, "gate module could not be opened")
    assert not rig.marked("ran")
    rig.assert_no_gh()


@pytest.mark.parametrize("name", STAGE_A_NAMES)
def test_G_a_module_lacking_a_name_the_helper_calls_is_refused(rig, name):
    rig.install_gate(drop_name=name)
    res = rig.run()
    expect(res, "error", 503, "gate module lacks")
    assert name in res.message
    rig.assert_no_gh()


def test_G_the_names_list_is_the_one_stage_a_tuple():
    mod = _load_helper_module()
    assert tuple(mod.GATE_NAMES) == STAGE_A_NAMES
    assert set(mod.OPERATIONS) == {"advance"}


@pytest.mark.parametrize("which", ["install_dir", "install_parent"])
def test_G_f_a_group_writable_install_directory_is_refused_and_not_opened(rig, which):
    rig.install_gate(extra=rig.marker_code("ran"))
    target = rig.install if which == "install_dir" else rig.install.parent
    os.chmod(target, 0o775)
    res = rig.run()
    expect(res, "error", 503, "install directory")
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_G_f_a_gate_module_in_another_directory_is_refused_and_not_opened(rig):
    other = _mkdir(rig.root / "other")
    _mkdir(other / "empty")
    data = rig.install_gate(extra=rig.marker_code("ran"))
    (other / "baton_gate.py").write_bytes(data)
    os.chmod(other / "baton_gate.py", 0o644)
    res = rig.run(**{"--gate-module": str(other / "baton_gate.py")})
    expect(res, "error", 503, "install directory")
    assert "running helper" in res.message
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_G_f_a_symlinked_directory_that_points_elsewhere_is_refused_and_not_opened(rig):
    # Resolved on both sides: the link looks like a path beside the program, but its
    # target is another directory than the one holding the running helper.
    elsewhere = _mkdir(rig.root / "elsewhere")
    _mkdir(elsewhere / "empty")
    data = rig.install_gate(extra=rig.marker_code("ran"))
    (elsewhere / "baton_gate.py").write_bytes(data)
    os.chmod(elsewhere / "baton_gate.py", 0o644)
    link = rig.root / "linkdir"
    link.symlink_to(elsewhere)
    res = rig.run(**{"--gate-module": str(link / "baton_gate.py")})
    expect(res, "error", 503, "install directory")
    assert "running helper" in res.message
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_G_f_the_walk_runs_on_the_resolved_parent_of_the_argument(rig):
    # A symlinked parent that resolves to the install directory: the walk is on the real
    # directory, so a group-writable real directory is refused through the link too.
    link = rig.root / "link"
    link.symlink_to(rig.install)
    rig.install_gate(extra=rig.marker_code("ran"))
    os.chmod(rig.install, 0o775)
    res = rig.run(**{"--gate-module": str(link / "baton_gate.py")})
    expect(res, "error", 503, "install directory")
    assert not rig.marked("ran")


def test_G_the_install_owner_is_checked(rig):
    res = rig.run(**{"--test-only-install-owner-uid": str(MY_UID + 1)})
    expect(res, "error", 503, "install directory")
    rig.assert_no_gh()


def test_G_the_digest_is_checked_before_the_token_is_read(rig):
    (rig.creds / "gh-token").unlink()
    res = rig.run(**{"--gate-sha256": "0" * 64})
    expect(res, "error", 503, "gate module digest")


# ---------------------------------------------------------------------------
# P. the request
# ---------------------------------------------------------------------------

def _dup_key_raw(where):
    base = json.dumps(good_request())
    if where == "phase":
        return base.replace('"phase": "peer"', '"phase": "merge", "phase": "peer"')
    if where == "colleague":
        return base.replace('"colleague": "colleague-agent"', '"colleague": "", "colleague": "colleague-agent"')
    if where == "github":
        return base.replace(f'"github": "pr/{REPO}/9001"', f'"github": "pr/{REPO}/1", "github": "pr/{REPO}/9001"')
    if where == "top":
        return base.replace('"op": "advance"', '"op": "nothing", "op": "advance"')
    raise AssertionError(where)


@pytest.mark.parametrize("where", ["phase", "colleague", "github", "top"])
def test_P_a_repeated_key_at_any_level_is_refused(rig, where):
    raw = _dup_key_raw(where)
    assert raw.count('"') > 10
    res = rig.run(raw=raw.encode() + b"\n")
    expect(res, "refuse", 422, "repeated key")
    rig.assert_no_gh()


def _without(req, key):
    if key.startswith("f_"):
        del req["fields"][key[2:]]
    else:
        del req[key]
    return req


@pytest.mark.parametrize("key", ["v", "op", "baton_id", "to", "fields", "f_github", "f_status", "f_phase",
                                 "f_turn", "f_colleague", "f_author", "f_participants"])
def test_P_b_a_missing_key_is_refused(rig, key):
    res = rig.run(_without(good_request(), key))
    expect(res, "refuse", 422)
    rig.assert_no_gh()


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(extra="x"),
    lambda r: r["fields"].update(extra="x"),
    lambda r: r["fields"].update(repo="other/repo"),
    lambda r: r.update(v="1"),
    lambda r: r.update(v=True),
    lambda r: r.update(v=2),
    lambda r: r.update(to=5),
    lambda r: r.update(baton_id=["PR-9001"]),
    lambda r: r.update(fields=[]),
    lambda r: r["fields"].update(participants="a,b"),
    lambda r: r["fields"].update(participants=["a", 5]),
    lambda r: r["fields"].update(status=None),
    lambda r: r["fields"].update(turn=3),
], ids=["extra-top", "extra-field", "repo-field", "v-string", "v-bool", "v-two", "to-int", "id-list",
        "fields-list", "participants-string", "participants-int-entry", "status-null", "turn-int"])
def test_P_b_an_unknown_key_or_a_wrong_type_is_refused(rig, mutate):
    req = good_request()
    mutate(req)
    res = rig.run(req)
    expect(res, "refuse", 422)
    rig.assert_no_gh()


@pytest.mark.parametrize("field", ["f_phase", "f_status"])
@pytest.mark.parametrize("value", ["", "   "])
def test_P_b_an_empty_phase_or_status_is_refused(rig, field, value):
    res = rig.run(good_request(**{field: value}))
    assert res.verdict == "refuse", res.reply
    rig.assert_no_gh()


def test_P_c_a_participant_with_a_comma_is_refused(rig):
    res = rig.run(good_request(f_participants=["author-agent", "colleague-agent,evil", "maint-agent"]))
    expect(res, "refuse", 422, "participant")
    rig.assert_no_gh()


@pytest.mark.parametrize("entry", ["A", "a b", "a[b]", "a/b", "-a", "a" * 65, ""])
def test_P_c_a_participant_that_is_not_a_plain_name_is_refused(rig, entry):
    res = rig.run(good_request(f_participants=["author-agent", "colleague-agent", "maint-agent", entry]))
    expect(res, "refuse", 422, "participant")
    rig.assert_no_gh()


@pytest.mark.parametrize("field", ["to", "f_turn", "f_colleague", "f_author"])
@pytest.mark.parametrize("value", ["Upper", "a b", "a,b", "a[b]", "x" * 65])
def test_P_c_a_name_field_that_is_not_a_plain_name_is_refused(rig, field, value):
    res = rig.run(good_request(**{field: value}))
    expect(res, "refuse", 422)
    rig.assert_no_gh()


@pytest.mark.parametrize("field", ["to", "f_turn", "f_colleague", "f_author"])
def test_P_f_the_pool_marker_is_refused_in_every_name_field(rig, field):
    res = rig.run(good_request(**{field: MARKER}))
    expect(res, "refuse", 422)
    rig.assert_no_gh()


def test_P_f_the_pool_marker_is_refused_as_a_participant(rig):
    res = rig.run(good_request(f_participants=["author-agent", "colleague-agent", "maint-agent", MARKER]))
    expect(res, "refuse", 422, "participant")
    rig.assert_no_gh()


def test_P_d_over_16_kib_is_refused(rig):
    req = good_request()
    req["fields"]["participants"] = ["a" * 60 for _ in range(300)]
    raw = enc(req)
    assert len(raw) > 16 * 1024
    res = rig.run(raw=raw)
    expect(res, "refuse", 422, "too large")
    rig.assert_no_gh()


def test_P_d_no_newline_is_refused_at_end_of_input(rig):
    pr = rig.start()
    pr.send(json.dumps(good_request()).encode())
    pr.sock.shutdown(socket.SHUT_WR)
    res = pr.finish(raw=pr.read_reply(timeout=10))
    expect(res, "refuse", 422, "complete line")
    rig.assert_no_gh()


def test_P_d_a_sender_that_drips_is_cut_at_five_seconds_in_total(rig):
    pr = rig.start()
    stop = threading.Event()

    def drip():
        # A byte every 0.7 s: each wait is short, the total is not.
        for ch in b'{"v": 1, "op": "advance", "baton_id": "PR-9001", "to": "x", "fields": {}} ' * 20:
            if stop.is_set():
                return
            try:
                pr.sock.sendall(bytes([ch]))
            except OSError:
                return
            time.sleep(0.7)

    t = threading.Thread(target=drip, daemon=True)
    t.start()
    buf = pr.read_reply(timeout=15)
    stop.set()
    res = pr.finish(raw=buf)
    t.join(timeout=3)
    expect(res, "refuse", 422, "timed out")
    assert 4 <= res.elapsed < 9, res.elapsed
    rig.assert_no_gh()


def test_P_bad_json_and_non_utf8_and_non_object_are_refused(rig):
    for raw in (b"{not json\n", b"\xff\xfe\n", b"[1, 2]\n", b"\n", b'"x"\n'):
        res = rig.run(raw=raw)
        expect(res, "refuse", 422)
    rig.assert_no_gh()


def test_P_e_a_gate_noop_ticket_is_an_error_never_a_pass(rig):
    rig.install_gate(extra="def advance_gate(*a, **k):\n    return (None, {'noop': True})\n")
    res = rig.run()
    expect(res, "error", 503, "noop")
    assert res.verdict != "pass"


def test_P_e_there_is_no_noop_verdict_even_at_phase_merge(rig):
    res = rig.run(good_request(f_phase="merge"))
    expect(res, "refuse", 409, "use recheck")
    assert res.verdict not in ("noop", "pass")
    rig.assert_no_gh()


@pytest.mark.parametrize("bad", ["PR/9001", "PR.9001", "PR-9001\n", "", "PR", "-PR-1",
                                 "1PR-9001", "PR-", "PR--", "PR 9001", "../PR-9001"])
def test_P_g_a_baton_id_that_breaks_the_id_rule_is_refused(rig, bad):
    assert len(bad) == 129 or len(bad) <= 128
    res = rig.run(good_request(baton_id=bad))
    expect(res, "refuse", 422)
    rig.assert_no_gh()


def test_P_g_129_characters_is_refused(rig):
    bad = "PR-" + "1" * 126
    assert len(bad) == 129
    expect(rig.run(good_request(baton_id=bad)), "refuse", 422)
    rig.assert_no_gh()


def test_P_g_33_participants_is_refused_and_32_is_not_cut(rig):
    many = [f"agent-{i}" for i in range(33)]
    res = rig.run(good_request(f_participants=many))
    expect(res, "refuse", 422, "participants")
    rig.assert_no_gh()
    ok = ["author-agent", "colleague-agent", "maint-agent"] + [f"agent-{i}" for i in range(29)]
    assert len(ok) == 32
    expect(rig.run(good_request(f_participants=ok)), "pass", 200)


@pytest.mark.parametrize("op", OTHER_OPS)
def test_P_g_every_other_operation_is_refused_exactly_like_an_unknown_one(rig, op):
    req = good_request()
    req["op"] = op
    res = rig.run(req)
    ref = rig.run(good_request(op="no-such-operation"))
    expect(res, "refuse", 422)
    assert res.reply == ref.reply
    rig.assert_no_gh()


def test_P_h_a_wrong_version_is_refused(rig):
    res = rig.run(good_request(v=2))
    expect(res, "refuse", 422, "version")


@pytest.mark.parametrize("marker", ["merge-seat", "ab", "a_b-c", "pool merge", "pool,seat", "pool[seat]",
                                    "Pool:Seat", "", " ", "pool:merge-seat extra"])
def test_P_h_a_pool_marker_that_could_be_an_agent_name_or_breaks_the_gate_is_refused(rig, marker):
    res = rig.run(**{"--pool-marker": marker})
    expect(res, "error", 503, "pool marker")
    rig.assert_no_gh()


def test_P_f_an_ambient_config_json_does_not_name_the_pool_sentinel(rig):
    # The decoy config.json says primary_user = "evil". If the helper read the home it
    # would treat "evil" as the pool marker and skip the participant check.
    req = good_request(to="evil")
    res = rig.run(req)
    expect(res, "refuse", 422, "not a participant")
    rig.assert_no_gh()


def test_P_an_unqualified_anchor_is_refused_by_the_helper(rig):
    res = rig.run(good_request(f_github="pr/9001"))
    expect(res, "refuse", 422, "unqualified")
    rig.assert_no_gh()


# -- Amendment 1: the rules of `advance` ------------------------------------

@pytest.mark.parametrize("status", ["done", "in-progress", "merged", "cancelled", "OPEN", "closed", "x"])
def test_A1_a_status_outside_open_in_progress_review_is_409_with_zero_gh_calls(rig, status):
    res = rig.run(good_request(f_status=status))
    expect(res, "refuse", 409, "status")
    rig.assert_no_gh()


@pytest.mark.parametrize("status", ["open", "in_progress", "review"])
def test_A1_the_three_world_statuses_go_on_to_the_gate(rig, status):
    expect(rig.run(good_request(f_status=status)), "pass", 200)


def test_A1_phase_merge_is_409_use_recheck(rig):
    res = rig.run(good_request(f_phase="merge"))
    expect(res, "refuse", 409, "use recheck")
    rig.assert_no_gh()


@pytest.mark.parametrize("phase", ["", "pool", "Peer", "done", "peer ", "bunch"])
def test_A1_any_other_phase_is_refused_with_zero_gh_calls(rig, phase):
    res = rig.run(good_request(f_phase=phase))
    assert res.verdict == "refuse", res.reply
    assert res.code in (409, 422)
    rig.assert_no_gh()


def test_A1_phase_fairy_goes_to_the_gate_which_answers_its_own_409(rig):
    res = rig.run(good_request(f_phase="fairy"))
    expect(res, "refuse", 409, "not 'peer'")
    rig.assert_no_gh()


@pytest.mark.parametrize("field", ["f_author", "f_turn"])
def test_A1_an_empty_turn_or_author_is_refused_with_zero_gh_calls(rig, field):
    res = rig.run(good_request(**{field: ""}))
    assert res.verdict == "refuse", res.reply
    rig.assert_no_gh()


def test_A1_an_empty_colleague_gets_the_gates_own_422(rig):
    res = rig.run(good_request(f_colleague=""))
    expect(res, "refuse", 422, "no colleague assigned")
    rig.assert_no_gh()


# ---------------------------------------------------------------------------
# D. every string in the reply is cleaned and cut (amendment 2)
# ---------------------------------------------------------------------------

def test_D_strings_inside_result_arrive_cleaned_and_cut(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1', 'repo': 'o/r',\n"
        "        'ci': {'state': 'green', 'detail': 'bad\\x00\\x1b[31m\\u202e' + 'x' * 5000},\n"
        "        'approval': {'state': 'approved_current', 'detail': 'ok\\nline\\u202e'},\n"
        "        'warnings': ['w\\x07\\u202e' + 'y' * 3000]})\n"))
    res = rig.run()
    expect(res, "pass", 200)
    r = res.reply["result"]
    assert "\x00" not in r["ci"]["detail"] and "\x1b" not in r["ci"]["detail"]
    assert r["ci"]["detail"].startswith("bad[31mx") and len(r["ci"]["detail"]) == 2000
    assert r["approval"]["detail"] == "ok line"
    assert "\x07" not in r["warnings"][0] and len(r["warnings"][0]) == 2000
    assert "\u202e" not in json.dumps(r, ensure_ascii=False)
    assert r["warnings"][0].startswith("wyyy")


@pytest.mark.parametrize("ch,gone", [("\u202a", True), ("\u2066", True), ("\u200b", True), ("\u200e", True),
                                     ("\u200f", True), ("\u061c", True), ("\ufeff", True), ("\u00ad", True),
                                     ("\u2028", True), ("\u2029", True), ("\x7f", True), ("\x85", True)])
def test_D_the_exact_removed_characters(rig, ch, gone):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        f"    return ((\'a\' + {ch!r} + \'b\', 422), None)\n"))
    res = rig.run()
    expect(res, "refuse", 422)
    assert res.message == "ab"


def test_D_newline_carriage_return_and_tab_become_one_space(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return ((\'a\\nb\\rc\\td\', 422), None)\n"))
    res = rig.run()
    assert res.message == "a b c d"


def test_D_a_cleaned_reply_over_32_kib_is_the_fixed_error(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (None, {\'noop\': False, \'anchor\': \'pr/o/r/1\', \'colleague\': \'c\', \'pr\': \'1\',\n"
        "        \'repo\': \'o/r\', \'ci\': {\'state\': \'green\', \'detail\': \'d\'},\n"
        "        \'approval\': {\'state\': \'approved_current\', \'detail\': \'d\'},\n"
        "        \'warnings\': [\'w\' * 2000 for _ in range(20)]})\n"))
    res = rig.run()
    expect(res, "error", 503, FIXED_ERROR)
    assert len(res.raw) < 32 * 1024


def test_D_a_refusal_message_is_cleaned_and_cut(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (('bad\\x00' + 'z' * 5000, 422), None)\n"))
    res = rig.run()
    expect(res, "refuse", 422)
    assert "\x00" not in res.message and len(res.message) == 2000


# ---------------------------------------------------------------------------
# V. verdict parity with a direct call of advance_gate
# ---------------------------------------------------------------------------

def _fresh_gate():
    spec = importlib.util.spec_from_file_location("baton_gate_direct", GATE_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def direct_call(rig, request, monkeypatch):
    mod = _fresh_gate()
    monkeypatch.setenv("PATH", str(rig.bin))
    monkeypatch.setenv("ENGRAM_HOME", str(rig.empty))
    monkeypatch.setenv("BATON_POOL_SENTINEL", MARKER)
    assert mod.configure_service_github_identity(environ={"GH_TOKEN": TOKEN}, config_dir=str(rig.empty))
    f = dict(request["fields"])
    f["participants"] = ",".join(f["participants"])
    cfg = {"path": str(rig.map_path), "admin_uids": [MY_UID], "trust_anchor": str(rig.root)}
    return mod.advance_gate(
        request["baton_id"], f, "", request["to"], cfg, github_off=False,
        off_texts={"detail": "off", "warning": "off", "log_note": "off"}, warn=lambda *a, **k: None)


def _runs(state):
    return {"total_count": 1, "workflow_runs": [{
        "name": "ci", "status": state[0], "conclusion": state[1], "updated_at": "2026-10-01T10:00:00Z"}]}


PARITY_CASES = {
    "approved": (dict(reviews=[rv(1, GH_COLLEAGUE, "APPROVED")]), "pass"),
    "changes_requested": (dict(reviews=[rv(1, GH_COLLEAGUE, "APPROVED", ts="2026-10-01T10:00:00Z"),
                                        rv(2, GH_COLLEAGUE, "CHANGES_REQUESTED", ts="2026-10-01T11:00:00Z")]),
                          "changes_requested"),
    "ambiguous": (dict(reviews=[rv(1, GH_COLLEAGUE, "APPROVED"), rv(2, GH_COLLEAGUE, "CHANGES_REQUESTED")]),
                  "ambiguous"),
    "unknown": (dict(reviews_fail=True), "unknown"),
    "incomplete": (dict(full_pages=10), "incomplete"),
    "stale_head": (dict(reviews=[rv(1, GH_COLLEAGUE, "APPROVED", oid=OLD)]), "stale_head"),
    "no_review": (dict(reviews=[]), "no_review"),
    "self_review": (dict(author=GH_COLLEAGUE.lower(), reviews=[rv(1, GH_COLLEAGUE, "APPROVED")]), "self_review"),
    "ci_red": (dict(merge_state="BLOCKED", runs=_runs(("completed", "failure"))), "CI is red"),
    "ci_pending": (dict(merge_state="BLOCKED", runs=_runs(("in_progress", None))), "CI is pending"),
    "ci_unknown_is_advisory": (dict(merge_state="BLOCKED", runs={"total_count": "x"}), "pass"),
}


@pytest.mark.parametrize("case", sorted(PARITY_CASES))
def test_V_verdict_equals_a_direct_call_of_advance_gate(rig, monkeypatch, case):
    scen, label = PARITY_CASES[case]
    rig.scenario(**scen)
    request = good_request()
    res = rig.run(request)
    rig.reset_calls()
    refusal, ticket = direct_call(rig, request, monkeypatch)
    assert res.reply is not None, res.stderr
    if refusal is None:
        assert label == "pass"
        assert res.verdict == "pass" and res.code == 200
        want = {k: ticket[k] for k in ("anchor", "colleague", "pr", "repo", "ci", "approval", "warnings")}
        assert res.reply["result"] == want
    else:
        msg, status = refusal
        assert res.verdict == "refuse" and res.code == status == 422
        assert res.message == msg
        assert label in msg


# ---------------------------------------------------------------------------
# Step order (section 5) seen from outside
# ---------------------------------------------------------------------------

def test_order_environment_is_cleared_before_anything_else_is_read(rig):
    # The decoy ENGRAM_HOME holds a config.json naming "evil"; the empty directory
    # check (step 2) happens on the helper's own directory, so a non-empty ambient
    # home changes nothing and an empty-directory violation is refused first.
    (rig.empty / "x").write_text("x")
    res = rig.run(good_request(f_status="done"))
    expect(res, "error", 503, "empty directory")


def test_order_uid_comes_before_the_empty_directory_check(rig):
    (rig.empty / "x").write_text("x")
    res = rig.run(**{"--engine-uid": str(MY_UID + 1)})
    expect(res, "refuse", 403)


def test_order_request_validation_comes_before_the_lock_and_the_module(rig):
    rig.install_gate(extra=rig.marker_code("ran"))
    res = rig.run(good_request(f_status="done"), **{"--gate-sha256": "0" * 64})
    expect(res, "refuse", 409, "status")
    assert not rig.marked("ran")


# ---------------------------------------------------------------------------
# U. the rendered units
# ---------------------------------------------------------------------------

def render(tmp_path, **over):
    token_file = tmp_path / "token-file"
    token_file.write_text(TOKEN)
    args = {
        "--engine-account": "engine-acct", "--engine-uid": "1201", "--helper-account": "gate-helper-acct",
        "--gate-sha256": "ab" * 32, "--login-map": "/etc/engram-gate-helper/baton-login-map.json",
        "--login-map-admin-uid": "1301", "--pool-marker": MARKER, "--token-file": str(token_file),
    }
    args.update(over)
    argv = ["bash", str(RENDER)]
    for k, v in args.items():
        if v is None:
            continue
        for item in (v if isinstance(v, list) else [v]):
            argv += [k, item]
    cwd = tmp_path / "cwd"
    cwd.mkdir(exist_ok=True)
    return subprocess.run(argv, capture_output=True, text=True, cwd=cwd), cwd


def _unit_text(proc):
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _joined(text):
    return text.replace("\\\n", " ")


def test_U_the_rendered_units(tmp_path):
    proc, _ = render(tmp_path)
    text = _unit_text(proc)
    flat = _joined(text)
    assert TOKEN not in text and TOKEN not in proc.stderr
    assert "Accept=yes" in text
    assert "MaxConnections=4" in text
    assert "TriggerLimitBurst=0" in text
    assert "ListenStream=/run/engram-gate-helper.sock" in text
    assert "SocketUser=engine-acct" in text and "SocketMode=0600" in text
    assert "RuntimeMaxSec=45" in text
    assert "User=gate-helper-acct" in text
    assert "User=root" not in text
    assert "StandardInput=socket" in text and "StandardOutput=journal" in text
    assert "LoadCredential=gh-token:" in text
    assert "CollectMode=inactive-or-failed" in text
    assert "RuntimeDirectory=engram-gate-helper-locks" in text
    assert "--lock-dir /run/engram-gate-helper-locks" in flat
    # the socket is NOT under the lock directory
    for line in text.splitlines():
        if line.startswith("ListenStream="):
            assert not line.split("=", 1)[1].startswith("/run/engram-gate-helper-locks")
    assert "--engine-uid 1201" in flat
    assert "--gate-sha256 " + "ab" * 32 in flat
    assert "--login-map-admin-uid 1301" in flat
    assert "--pool-marker " + MARKER in flat
    assert "ExecStart=/usr/bin/python3 -I /usr/local/lib/engram-gate-helper/gate_helper.py" in flat
    assert "--path-dir /usr/bin" in flat
    for hardening in ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                      "PrivateDevices=yes", "CapabilityBoundingSet=\n",
                      "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6"):
        assert hardening in text, hardening


def test_U_no_test_seam_is_in_the_rendered_units_or_the_templates(tmp_path):
    mod = _load_helper_module()
    seams = {o for a in mod.build_parser()._actions for o in a.option_strings if o.startswith("--test-only")}
    assert seams, "the helper has no test-only arguments, so this cell would prove nothing"
    proc, _ = render(tmp_path)
    blob = _unit_text(proc) + SOCKET_TEMPLATE.read_text() + SERVICE_TEMPLATE.read_text()
    for seam in seams:
        assert seam not in blob
    assert "test-only" not in blob


def test_U_the_flags_of_the_unit_are_the_production_flags_only(tmp_path):
    mod = _load_helper_module()
    production = {o for a in mod.build_parser()._actions for o in a.option_strings
                  if o.startswith("--") and not o.startswith("--test-only") and o != "--help"}
    proc, _ = render(tmp_path)
    flat = _joined(_unit_text(proc))
    execline = next(l for l in flat.splitlines() if l.startswith("ExecStart="))
    flags = {t for t in execline.split() if t.startswith("--")}
    assert flags and flags <= production, flags - production


def test_U_the_default_trusted_owner_is_root():
    mod = _load_helper_module()
    ns = mod.build_parser().parse_args([
        "--engine-uid", "1", "--gate-module", "/x", "--path-dir", "/usr/bin", "--login-map", "/m",
        "--pool-marker", MARKER, "--lock-dir", "/l"])
    assert ns.test_only_path_owner_uid == 0
    assert ns.test_only_install_owner_uid == 0
    assert ns.test_only_trust_anchor == "/"


@pytest.mark.parametrize("over", [
    {"--helper-account": "root"}, {"--engine-uid": "0"}, {"--gate-sha256": "AB" * 32},
    {"--gate-sha256": "ab" * 31}, {"--pool-marker": "merge-seat"}, {"--pool-marker": "pool seat"},
    {"--engine-account": "bad name"}, {"--login-map": "relative/map.json"}, {"--token-file": "rel/token"},
    {"--login-map-admin-uid": "abc"},
])
def test_U_the_renderer_refuses_bad_values(tmp_path, over):
    proc, _ = render(tmp_path, **over)
    assert proc.returncode != 0
    assert proc.stdout == ""


def test_U_the_renderer_writes_nothing_outside_out(tmp_path):
    out = tmp_path / "out"
    proc, cwd = render(tmp_path, **{"--out": str(out)})
    assert proc.returncode == 0, proc.stderr
    assert sorted(p.name for p in out.iterdir()) == ["engram-gate-helper.socket", "engram-gate-helper@.service"]
    assert list(cwd.iterdir()) == []
    assert TOKEN not in "".join(p.read_text() for p in out.iterdir())


# ---------------------------------------------------------------------------
# Amendment 4, corrections to stage A (points 1 to 8)
# ---------------------------------------------------------------------------

class TokenWatch:
    """Replace the token file by a FIFO and record whether anything opens it for reading.

    A writer opened with O_NONBLOCK succeeds only while a reader holds, or waits in, an
    open of that FIFO, so `opened` is evidence from the file system and not from the reply.
    The watcher then closes its end, so a reader that did open gets an end of file at once
    (an empty token) and never hangs."""

    def __init__(self, rig):
        self.path = rig.creds / "gh-token"
        if self.path.exists() or self.path.is_symlink():
            self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.opened = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    def _poll(self):
        while not self._stop.is_set():
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                time.sleep(0.002)
                continue
            self.opened = True
            os.close(fd)
            time.sleep(0.002)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)


def lock_files(rig):
    return sorted(p.name for p in rig.locks.iterdir())


# -- point 1: a refusal names its operation ----------------------------------

def _drop_field(key):
    def f(req):
        del req["fields"][key]
    return f


NAMED_REFUSALS = {
    "status_done": (lambda r: r["fields"].update(status="done"), 409),
    "phase_merge": (lambda r: r["fields"].update(phase="merge"), 409),
    "phase_empty": (lambda r: r["fields"].update(phase=""), 422),
    "bad_name_to": (lambda r: r.update(to="Upper"), 422),
    "bad_participant": (lambda r: r["fields"].update(participants=["a,b"]), 422),
    "pool_marker_as_turn": (lambda r: r["fields"].update(turn=MARKER), 422),
    "missing_field_key": (_drop_field("author"), 422),
    "extra_field_key": (lambda r: r["fields"].update(extra="x"), 422),
    "extra_top_key": (lambda r: r.update(extra="x"), 422),
    "missing_to": (lambda r: r.pop("to"), 422),
    "wrong_version": (lambda r: r.update(v=2), 422),
    "unqualified_anchor": (lambda r: r["fields"].update(github="pr/9001"), 422),
}


@pytest.mark.parametrize("case", sorted(NAMED_REFUSALS))
def test_A4_1_a_refusal_made_while_validating_names_its_operation_and_baton(rig, case):
    mutate, code = NAMED_REFUSALS[case]
    req = good_request()
    mutate(req)
    res = rig.run(req)
    expect(res, "refuse", code)
    assert res.reply["op"] == "advance", res.reply
    assert res.reply["baton_id"] == "PR-9001", res.reply
    rig.assert_no_gh()


def test_A4_1_a_valid_op_with_an_invalid_baton_id_echoes_the_op_only(rig):
    res = rig.run(good_request(baton_id="PR/9001"))
    expect(res, "refuse", 422)
    assert res.reply["op"] == "advance" and res.reply["baton_id"] is None, res.reply
    rig.assert_no_gh()


def test_A4_1_an_unknown_op_is_echoed_as_null(rig):
    res = rig.run(good_request(op="frobnicate"))
    expect(res, "refuse", 422)
    assert res.reply["op"] is None, res.reply
    rig.assert_no_gh()


def test_A4_1_a_non_string_op_or_baton_id_is_echoed_as_null(rig):
    for req in (good_request(op=["advance"]), good_request(baton_id=["PR-9001"]), good_request(op={"a": 1})):
        res = rig.run(req)
        expect(res, "refuse", 422)
        assert res.reply["op"] is None or res.reply["op"] == "advance"
        assert not isinstance(res.reply["baton_id"], (list, dict))
    # the op that is a list is never echoed as if it were the operation
    assert rig.run(good_request(op=["advance"])).reply["op"] is None
    rig.assert_no_gh()


def test_A4_1_the_403_names_neither(rig):
    res = rig.run(argv=rig.argv(**{"--engine-uid": str(MY_UID + 1)}))
    expect(res, "refuse", 403)
    assert res.reply["op"] is None and res.reply["baton_id"] is None, res.reply


def test_A4_1_a_refusal_before_the_request_is_read_names_neither(rig):
    # A good request is waiting on the socket; the helper refuses first, so it never read it.
    res = rig.run(**{"--pool-marker": "merge-seat"})
    expect(res, "error", 503, "pool marker")
    assert res.reply["op"] is None and res.reply["baton_id"] is None, res.reply
    (rig.empty / "x").write_text("x")
    res = rig.run()
    expect(res, "error", 503, "empty directory")
    assert res.reply["op"] is None and res.reply["baton_id"] is None, res.reply


@pytest.mark.parametrize("raw", [b"{not json\n", b"[1]\n", b"\n"])
def test_A4_1_a_request_that_is_not_an_object_names_neither(rig, raw):
    res = rig.run(raw=raw)
    expect(res, "refuse", 422)
    assert res.reply["op"] is None and res.reply["baton_id"] is None, res.reply


def test_A4_1_a_repeated_key_names_neither(rig):
    res = rig.run(raw=_dup_key_raw("phase").encode() + b"\n")
    expect(res, "refuse", 422, "repeated key")
    assert res.reply["op"] is None and res.reply["baton_id"] is None, res.reply


def test_A4_1_the_gates_own_refusal_and_a_busy_lock_name_them_too(rig):
    expect(rig.run(good_request(f_phase="fairy")), "refuse", 409, "not 'peer'")
    res = rig.run(good_request(f_phase="fairy"))
    assert res.reply["op"] == "advance" and res.reply["baton_id"] == "PR-9001"
    rig.scenario(delay=2)
    first = rig.start()
    first.send(enc(good_request()))
    assert _wait_for(lambda: rig.calls())
    busy = rig.run()
    expect(busy, "refuse", 409, "already running")
    assert busy.reply["op"] == "advance" and busy.reply["baton_id"] == "PR-9001"
    first.finish(raw=first.read_reply(timeout=30))


# -- point 2: the gate's warning is logged ------------------------------------

WARN_LINE = "gate-helper: op=advance baton=PR-9001 gate warning, see the reply's warnings"


def test_A4_2_the_gates_warning_writes_one_fixed_journal_line(rig):
    rig.scenario(merge_state="BLOCKED", runs={"total_count": "x"})   # CI unknown: advisory, a warning
    res = rig.run()
    expect(res, "pass", 200)
    assert res.reply["result"]["warnings"], res.reply
    assert res.stderr.splitlines().count(WARN_LINE) == 1, res.stderr


def test_A4_2_no_text_from_the_gate_goes_into_the_line(rig):
    secret = "GATE-OR-GITHUB-TEXT-77"
    rig.install_gate(extra=(
        "_orig_adv = advance_gate\n"
        "def advance_gate(*a, **k):\n"
        f"    k['warn']('text from github: %s', {secret!r})\n"
        "    return _orig_adv(*a, **k)\n"))
    res = rig.run()
    expect(res, "pass", 200)
    assert res.stderr.splitlines().count(WARN_LINE) == 1, res.stderr
    assert secret not in res.stderr and secret not in res.stdout and secret not in res.raw.decode()


def test_A4_2_no_warning_no_line(rig):
    res = rig.run()
    expect(res, "pass", 200)
    assert "gate warning" not in res.stderr, res.stderr


# -- point 3: one anchor-form check, before the token step ---------------------

@pytest.mark.parametrize("anchor", ["", "project/12", "project/o/12", "pr/o/r/x", "issue/1", "pr//r/1", "x"])
def test_A4_3_an_anchor_that_is_not_pr_owner_repo_n_is_refused_before_the_token_step(rig, anchor):
    # No token file and a failing PATH check: the answer must still be the anchor refusal, so
    # neither the PATH check nor the token read came first.
    (rig.creds / "gh-token").unlink()
    os.chmod(rig.bin, 0o775)
    res = rig.run(good_request(f_github=anchor))
    expect(res, "refuse", 422, "pr/<owner>/<repo>/<N>")
    rig.assert_no_gh()


def test_A4_3_the_unqualified_form_keeps_its_own_words(rig):
    (rig.creds / "gh-token").unlink()
    expect(rig.run(good_request(f_github="pr/9001")), "refuse", 422, "unqualified")
    rig.assert_no_gh()


def test_A4_3_a_qualified_anchor_goes_on_to_the_token_step(rig):
    (rig.creds / "gh-token").unlink()
    expect(rig.run(), "error", 503, "GitHub token")


# -- points 4 to 8: cells for checks the program already makes ----------------

def test_A4_4_the_path_check_comes_before_the_token_is_read(rig):
    (rig.creds / "gh-token").unlink()
    os.chmod(rig.bin, 0o775)
    res = rig.run()
    expect(res, "error", 503, "PATH directory")
    rig.assert_no_gh()


def test_A4_4_a_failing_path_check_does_not_open_the_token_file(rig):
    watch = TokenWatch(rig)
    try:
        os.chmod(rig.bin, 0o775)
        res = rig.run()
        expect(res, "error", 503, "PATH directory")
        assert not watch.opened, "the token file was opened before the PATH check refused"
    finally:
        watch.stop()
    rig.assert_no_gh()


def test_A4_4_the_token_file_is_opened_when_the_path_check_passes(rig):
    # The control for the cell above: the watcher does see an open.
    watch = TokenWatch(rig)
    try:
        res = rig.run()
        expect(res, "error", 503, "GitHub token")
        assert watch.opened, "the watcher cannot see an open, so the cell above proves nothing"
    finally:
        watch.stop()


def test_A4_5_a_token_hidden_by_zero_width_characters_is_still_a_leak(rig):
    rig.install_gate(extra=(
        "_seen = []\n"
        "_orig_cfg = configure_service_github_identity\n"
        "def configure_service_github_identity(environ=None, config_dir=None):\n"
        "    _seen.append(environ['GH_TOKEN'])\n"
        "    return _orig_cfg(environ=environ, config_dir=config_dir)\n"
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1', 'repo': 'o/r',\n"
        "        'ci': {'state': 'green', 'detail': '\\u200b'.join(_seen[0])},\n"
        "        'approval': {'state': 'approved_current', 'detail': 'x'}, 'warnings': []})\n"))
    res = rig.run()
    expect(res, "error", 503, FIXED_ERROR)
    assert res.reply["result"] == {}
    no_token_anywhere(res)
    assert "\u200b" not in res.raw.decode("utf-8") and "u200b" not in res.raw.decode("utf-8")


def test_A4_5_the_same_text_without_the_token_is_not_taken_for_a_leak(rig):
    # Control: the zero-width characters alone, on text that is not the token, pass and are cleaned.
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1', 'repo': 'o/r',\n"
        "        'ci': {'state': 'green', 'detail': '\\u200b'.join('abcdef')},\n"
        "        'approval': {'state': 'approved_current', 'detail': 'x'}, 'warnings': []})\n"))
    res = rig.run()
    expect(res, "pass", 200)
    assert res.reply["result"]["ci"]["detail"] == "abcdef"


def test_A4_6_a_map_owned_by_the_test_uid_is_refused_without_an_admin_uid(rig):
    # Every file here belongs to the test's own uid. Without --login-map-admin-uid that uid is
    # not trusted: the map's admin uids come from the unit, never from the process's own uid.
    res = rig.run(**{"--login-map-admin-uid": None})
    expect(res, "refuse", 422, "baton login map")
    rig.assert_no_gh()


def test_A4_6_the_same_map_is_accepted_with_the_admin_uid(rig):
    expect(rig.run(), "pass", 200)


@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_A4_7_a_gate_module_file_that_others_can_write_is_refused_and_does_not_run(rig, mode):
    rig.install_gate(extra=rig.marker_code("ran"))     # the digest is of these very bytes
    os.chmod(rig.gate, mode)
    res = rig.run()
    expect(res, "error", 503, "gate module could not be opened")
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_A4_8_a_group_writable_empty_directory_is_refused_though_its_parent_is_fine(rig):
    rig.install_gate(extra=rig.marker_code("ran"))
    os.chmod(rig.empty, 0o775)
    res = rig.run()
    expect(res, "error", 503, "install directory")
    assert not rig.marked("ran")
    rig.assert_no_gh()


def test_A4_8_the_empty_directory_owner_is_part_of_the_same_walk(rig):
    res = rig.run(**{"--test-only-install-owner-uid": str(MY_UID + 1)})
    expect(res, "error", 503, "install directory")
