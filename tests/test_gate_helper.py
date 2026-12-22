"""Contract cells for the gate helper, slice 4 stage A (src/gate_helper/).

Written BEFORE the program (contract-first). Every cell runs the REAL program
(`python3 -I src/gate_helper/gate_helper.py`) as a subprocess with one end of a
socket pair as file descriptor 0 and stdout / stderr captured separately, the REAL
shared gate module (`src/engram/tools/baton_gate.py`, or a byte-changed copy with its
own matching digest), and a fake `gh` that logs every call.

Stage A: operation `advance`. Stage B (the second half of this file) adds `classify`,
`recheck`, `review_ci`, `anchor_check` and `terminal`; their cells were written before
their rows.

Test files belong to the test's own uid, not root, so the trusted owner of the PATH
chain, of the install chain and of the map are test-only arguments of the program
(`--test-only-*`); their default is root, and the rendered units must not carry them
(cell U). No check skips itself because a test runs it: the tests move the owner and
the trust anchor, never switch a check off.

The helper reads the caller's uid with SO_PEERCRED, so it is Linux-only. Where
SO_PEERCRED is missing (macOS), the cells that start the helper are skipped by the
test file; cells that only import the helper module, run the render script or read
files run everywhere. This is a skip of whole cells for the platform, not a check of
the helper switching itself off.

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

# The thirteen names the helper calls on the loaded gate module (spec section 5, step 6).
GATE_NAMES_ALL = ("_is_pr_baton", "_is_maintainer_flip", "PoolSentinelUnresolved", "advance_gate",
                  "configure_service_github_identity", "_parse_github_anchor", "_load_login_map",
                  "LoginMapError", "_anchor_id_binding_refusal", "_pr_ci_state", "_pr_identity",
                  "pr_author_refusal", "pr_terminal_state")
STAGE_A_NAMES = GATE_NAMES_ALL

# The closed list: everything else is refused like any unknown operation.
OTHER_OPS = ["preflip", "frobnicate"]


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
if S.get("hold_file"):
    # The FIRST call to get here waits until the file exists; every later call goes on at once.
    try:
        _fd = os.open(S["hold_file"] + ".held", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        pass
    else:
        os.close(_fd)
        _end = time.time() + 40
        while not os.path.exists(S["hold_file"]) and time.time() < _end:
            time.sleep(0.02)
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
    elif fields == "number,author":
        if S.get("identity_fail"):
            fail(S["identity_fail"])
        out({{"number": int(argv[2]), "author": {{"login": S.get("author", "example-gh-author")}}}})
    elif fields == "state":
        if S.get("state_fail"):
            fail(S["state_fail"])
        out(S["pr_state_body"] if "pr_state_body" in S else {{"state": S.get("pr_state", "OPEN")}})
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
        if not hasattr(socket, "SO_PEERCRED"):
            pytest.skip("the gate helper reads the caller's uid with SO_PEERCRED, which this "
                        "platform does not have: the helper is Linux-only")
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


def test_G_the_names_list_is_the_one_tuple_of_thirteen():
    mod = _load_helper_module()
    assert tuple(mod.GATE_NAMES) == GATE_NAMES_ALL
    assert set(mod.OPERATIONS) == {"classify", "advance", "recheck", "review_ci", "anchor_check", "terminal"}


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


# ===========================================================================
# STAGE B: classify, recheck, review_ci, anchor_check, terminal
# Cells written before the rows (contract-first). Every cell runs the real program.
# ===========================================================================

from concurrent.futures import ThreadPoolExecutor  # noqa: E402

BOARD_SRC = ROOT / "src" / "forum" / "board_projects.py"

WORDS = {"classify": "answer", "advance": "pass", "recheck": "pass",
         "review_ci": "answer", "anchor_check": "pass", "terminal": "answer"}
ALL_OPS = sorted(WORDS)
GITHUB_OPS = ["advance", "recheck", "review_ci", "anchor_check", "terminal"]
NEW_GITHUB_OPS = ["recheck", "review_ci", "anchor_check", "terminal"]
LOCK_OPS = GITHUB_OPS
ANCHOR = f"pr/{REPO}/9001"


def op_request(op, **over):
    """A good request for each operation. `f_<key>` changes a field, anything else a top key."""
    if op == "advance":
        return good_request(**over)
    if op == "recheck":
        return good_request(**{"op": "recheck", "f_phase": "merge", **over})
    req = {"v": 1, "op": op, "baton_id": "PR-9001"}
    if op == "classify":
        req["to"] = "maint-agent"
        req["fields"] = {"github": ANCHOR, "turn": "author-agent", "colleague": "colleague-agent",
                         "author": "author-agent"}
    elif op in ("review_ci", "terminal"):
        req["fields"] = {"github": ANCHOR}
    elif op == "anchor_check":
        req["fields"] = {"github": ANCHOR, "participants": ["author-agent", "colleague-agent"],
                         "colleague": "colleague-agent"}
    else:
        raise AssertionError(op)
    for k, v in over.items():
        if k.startswith("f_"):
            req["fields"][k[2:]] = v
        else:
            req[k] = v
    return req


def reply_without_op(res):
    return {k: v for k, v in res.reply.items() if k != "op"}


class Held:
    """A request really in progress: the fake gh's first call waits on a file the test controls."""

    def __init__(self, rig, req):
        self.rig = rig
        self.hold = rig.root / "hold"
        rig.scenario(hold_file=str(self.hold))
        self.proc = rig.start()
        self.proc.send(enc(req))
        assert _wait_for(lambda: Path(str(self.hold) + ".held").exists(), 15), "the request never reached gh"

    def release(self) -> Result:
        self.hold.write_text("go")
        return self.proc.finish(raw=self.proc.read_reply(timeout=30))


# ---------------------------------------------------------------------------
# The table, and the main path that reads it
# ---------------------------------------------------------------------------

EXPECTED_ROWS = {
    # op: (top keys, field keys, takes lock, needs token, needs map, needs binding, yes word)
    "classify": ({"v", "op", "baton_id", "to", "fields"}, {"github", "turn", "colleague", "author"},
                 False, False, False, False, "answer"),
    "advance": ({"v", "op", "baton_id", "to", "fields"},
                {"github", "status", "phase", "turn", "colleague", "author", "participants"},
                True, True, True, False, "pass"),
    "recheck": ({"v", "op", "baton_id", "to", "fields"},
                {"github", "status", "phase", "turn", "colleague", "author", "participants"},
                True, True, True, False, "pass"),
    "review_ci": ({"v", "op", "baton_id", "fields"}, {"github"}, True, True, True, True, "answer"),
    "anchor_check": ({"v", "op", "baton_id", "fields"}, {"github", "participants", "colleague"},
                     True, True, True, True, "pass"),
    "terminal": ({"v", "op", "baton_id", "fields"}, {"github"}, True, True, True, True, "answer"),
}


def test_B_the_table_holds_what_the_spec_says_for_every_row():
    mod = _load_helper_module()
    assert set(mod.OPERATIONS) == set(EXPECTED_ROWS)
    for op, (top, _fields, lock, token, mp, binding, word) in EXPECTED_ROWS.items():
        row = mod.OPERATIONS[op]
        assert (set(row.keys), row.takes_lock, row.needs_token, row.needs_map, row.needs_binding,
                row.yes_word) == (top, lock, token, mp, binding, word), op


def test_B_the_main_path_does_not_name_an_operation():
    mod = _load_helper_module()
    import inspect
    src = inspect.getsource(mod.serve) + inspect.getsource(mod.build_reply)
    for op in WORDS:
        assert f'"{op}"' not in src and f"'{op}'" not in src, f"the main path names {op}"


@pytest.mark.parametrize("op", ALL_OPS)
def test_E_a_missing_key_and_an_extra_key_are_refused_at_every_level(rig, op):
    top, fields = EXPECTED_ROWS[op][0], EXPECTED_ROWS[op][1]
    # a key that belongs to another operation; advance and recheck hold every other field, so "extra"
    foreign_field = next(k for k in ("status", "phase", "participants", "turn", "colleague", "author", "extra")
                         if k not in fields)
    foreign_top = "to" if "to" not in top else "extra"
    cases = []
    for key in top:                                    # one missing top-level key
        r = op_request(op)
        del r[key]
        cases.append(("missing top " + key, r))
    for key in fields:                                 # one missing field key
        r = op_request(op)
        del r["fields"][key]
        cases.append(("missing field " + key, r))
    r = op_request(op)
    r[foreign_top] = "maint-agent"
    cases.append(("extra top " + foreign_top, r))
    r = op_request(op)
    r["fields"][foreign_field] = "x"
    cases.append(("extra field " + foreign_field, r))
    r = op_request(op)
    r["fields"]["repo"] = "other/repo"
    cases.append(("a field that names a repository", r))
    for label, req in cases:
        res = rig.run(req)
        assert res.verdict == "refuse" and res.code == 422, (label, res.reply)
    rig.assert_no_gh()


# ---------------------------------------------------------------------------
# K. classify
# ---------------------------------------------------------------------------

def _direct_gate(rig, monkeypatch):
    mod = _fresh_gate()
    monkeypatch.setenv("ENGRAM_HOME", str(rig.empty))
    monkeypatch.setenv("BATON_POOL_SENTINEL", MARKER)
    return mod


def _classify(rig, **over):
    return rig.run(op_request("classify", **over))


def test_K_the_answer_is_the_two_module_functions_for_every_row_of_the_truth_table(rig, monkeypatch):
    gate = _direct_gate(rig, monkeypatch)
    names = ("agent-a", "agent-b", "agent-c")
    ctx = [(to, turn, col, author)
           for to in names for turn in ("agent-a", "agent-b", "")
           for col in ("agent-a", "agent-c", "") for author in ("agent-a", "agent-b", "")]
    assert len(ctx) == 81

    def one(row):
        to, turn, col, author = row
        res = _classify(rig, to=to, f_turn=turn, f_colleague=col, f_author=author)
        return row, res

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, ctx))
    seen = set()
    for (to, turn, col, author), res in results:
        want = gate._is_maintainer_flip(to, turn, col, author)
        seen.add(want)
        expect(res, "answer", 200)
        assert res.reply["result"]["is_merge_seat"] is want, (to, turn, col, author, res.reply)
    assert seen == {True, False}, "the grid must cover both answers"
    rig.assert_no_gh()


def test_K_is_pr_equals_the_module_function_for_bunch_unqualified_and_empty_anchors(rig, monkeypatch):
    gate = _direct_gate(rig, monkeypatch)
    ids = ["PR-9001", "pool-12", "UMWELT-PR-7", "bunch-x"]
    anchors = ["", "pr/o/r/1", "pr/1", "project/12", "project/o/12", "bogus-anchor"]
    rows = [(i, a) for i in ids for a in anchors]

    def one(row):
        bid, anchor = row
        return row, rig.run(op_request("classify", baton_id=bid, f_github=anchor))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, rows))
    seen = set()
    for (bid, anchor), res in results:
        want = gate._is_pr_baton(bid, {"github": anchor})
        seen.add(want)
        expect(res, "answer", 200)
        assert res.reply["result"]["is_pr"] is want, (bid, anchor, res.reply)
    assert seen == {True, False}
    # the three shapes the spec names, said outright
    assert rig.run(op_request("classify", baton_id="PR-12", f_github="pr/12")).reply["result"]["is_pr"] is True
    assert rig.run(op_request("classify", baton_id="PR-12", f_github="")).reply["result"]["is_pr"] is True
    assert rig.run(op_request("classify", baton_id="pool-12", f_github="project/12")).reply["result"]["is_pr"] is False
    rig.assert_no_gh()


def test_K_an_empty_author_gates_more_never_less(rig):
    # With an empty author nobody is exempt as "the author", so a flip to them reads as a merge-seat flip.
    r = _classify(rig, to="agent-x", f_turn="agent-y", f_colleague="agent-z", f_author="")
    assert r.reply["result"]["is_merge_seat"] is True
    r = _classify(rig, to="agent-x", f_turn="agent-y", f_colleague="agent-z", f_author="agent-x")
    assert r.reply["result"]["is_merge_seat"] is False
    r = _classify(rig, to="agent-x", f_turn="agent-y", f_colleague="", f_author="")
    assert r.reply["result"]["is_merge_seat"] is True


def test_K_the_reply_shape_is_two_booleans(rig):
    res = _classify(rig)
    expect(res, "answer", 200)
    assert set(res.reply["result"]) == {"is_pr", "is_merge_seat"}
    assert all(isinstance(v, bool) for v in res.reply["result"].values())
    assert res.reply["op"] == "classify" and res.reply["baton_id"] == "PR-9001"


def test_K_an_unresolved_pool_marker_is_503_never_false(rig):
    rig.install_gate(extra=(
        "def _is_maintainer_flip(*a, **k):\n"
        "    raise PoolSentinelUnresolved('cannot determine pool sentinel: SECRET-DETAIL')\n"))
    res = _classify(rig)
    expect(res, "error", 503)
    assert res.reply["result"] == {}
    assert "SECRET-DETAIL" not in res.raw.decode() + res.stderr + res.stdout
    assert res.verdict != "answer"


def test_K_it_answers_with_no_token_file_no_map_and_a_failing_path_check(rig):
    (rig.creds / "gh-token").unlink()
    os.chmod(rig.bin, 0o775)                                      # the PATH check would fail
    os.chmod(rig.locks, 0)                                        # a lock could not even be made
    try:
        res = rig.run(op_request("classify"), **{"--login-map": str(rig.root / "no-such-map.json")})
    finally:
        os.chmod(rig.locks, 0o700)
    expect(res, "answer", 200)
    rig.assert_no_gh()
    assert lock_files(rig) == []


def test_K_the_token_file_is_not_opened_and_no_lock_file_is_made(rig):
    watch = TokenWatch(rig)
    try:
        os.chmod(rig.bin, 0o775)
        res = _classify(rig)
        expect(res, "answer", 200)
        assert not watch.opened, "classify opened the token file"
    finally:
        watch.stop()
    assert lock_files(rig) == [], "classify made a lock file"
    rig.assert_no_gh()


def test_K_two_at_once_on_one_baton_both_answer(rig):
    procs = [rig.start() for _ in range(3)]
    for p in procs:
        p.send(enc(op_request("classify")))
    results = [p.finish(raw=p.read_reply(timeout=30)) for p in procs]
    for r in results:
        expect(r, "answer", 200)
    assert lock_files(rig) == []


@pytest.mark.parametrize("held_op", ["advance", "recheck"])
def test_K_two_at_once_also_while_an_advance_holds_its_lock(rig, held_op):
    held = Held(rig, op_request(held_op))
    try:
        assert len(lock_files(rig)) == 1, "the held request does not hold a lock"
        procs = [rig.start() for _ in range(2)]
        for p in procs:
            p.send(enc(op_request("classify")))
        results = [p.finish(raw=p.read_reply(timeout=30)) for p in procs]
        for r in results:
            expect(r, "answer", 200)
        # the held one is still held: its gh call has not been released
        assert held.proc.p.poll() is None
    finally:
        done = held.release()
    expect(done, "pass", 200)
    assert len(lock_files(rig)) == 1, "classify made a lock file of its own"


def test_K_it_still_loads_and_hash_checks_the_gate_module(rig):
    rig.install_gate(extra=rig.marker_code("ran"))
    res = rig.run(op_request("classify"), **{"--gate-sha256": "0" * 64})
    expect(res, "error", 503, "gate module digest")
    assert not rig.marked("ran")
    rig.install_gate(drop_name="_is_maintainer_flip")
    res = _classify(rig)
    expect(res, "error", 503, "gate module lacks")
    rig.install_gate()
    res = rig.run(op_request("classify"), **{"--test-only-install-owner-uid": str(MY_UID + 1)})
    expect(res, "error", 503, "install directory")


@pytest.mark.parametrize("field,value", [
    ("github", "x" * 201), ("github", "pr/\u00e9/r/1"), ("github", "pr/o/r/1\n"), ("github", "pr/o\x01/r/1"),
    ("github", "pr/o/r/1\u202e"), ("github", 5), ("github", None),
    ("turn", "Upper"), ("turn", MARKER), ("colleague", MARKER), ("author", MARKER), ("author", "a,b"),
    ("colleague", "a b"), ("turn", 7),
])
def test_K_the_fields_are_checked_for_size_and_characters_and_names(rig, field, value):
    res = _classify(rig, **{"f_" + field: value})
    expect(res, "refuse", 422)
    assert res.reply["op"] == "classify"
    rig.assert_no_gh()


def test_K_a_github_value_of_exactly_200_printable_characters_is_accepted(rig):
    res = _classify(rig, f_github="p" * 200)
    expect(res, "answer", 200)


@pytest.mark.parametrize("to", ["", "Upper", MARKER, "a,b", "x" * 65, 5, None])
def test_K_the_target_must_be_a_plain_name_and_never_the_pool_marker(rig, to):
    res = _classify(rig, to=to)
    expect(res, "refuse", 422)
    rig.assert_no_gh()


# ---------------------------------------------------------------------------
# A. the verdict words
# ---------------------------------------------------------------------------

def test_A_the_table_gives_the_word_each_operation_may_say():
    mod = _load_helper_module()
    for op, word in WORDS.items():
        assert mod.OPERATIONS[op].yes_word == word, op


@pytest.mark.parametrize("op", ALL_OPS)
def test_A_a_yes_is_in_the_operations_own_word_and_a_no_is_never_the_other_word(rig, op):
    res = rig.run(op_request(op))
    expect(res, WORDS[op], 200)
    other = "answer" if WORDS[op] == "pass" else "pass"
    # a refusal, an error and a busy answer carry neither yes-word
    bad = op_request(op)
    bad["fields"]["github"] = "pr/9001" if op != "classify" else "x" * 300
    ref = rig.run(bad)
    assert ref.verdict == "refuse" and ref.verdict not in WORDS.values()
    rig.install_gate(extra="def advance_gate(*a, **k):\n    raise RuntimeError('x')\n"
                           "def _pr_ci_state(*a, **k):\n    raise RuntimeError('x')\n"
                           "def _pr_identity(*a, **k):\n    raise RuntimeError('x')\n"
                           "def pr_terminal_state(*a, **k):\n    raise RuntimeError('x')\n"
                           "def _is_pr_baton(*a, **k):\n    raise RuntimeError('x')\n")
    err = rig.run(op_request(op))
    expect(err, "error", 503, FIXED_ERROR)
    assert err.verdict != other


# ---------------------------------------------------------------------------
# C. recheck
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("phase", ["peer", "fairy", "", "pool", "Merge", "merge "])
def test_C_a_phase_other_than_merge_is_refused_with_zero_gh_calls(rig, phase):
    res = rig.run(op_request("recheck", f_phase=phase))
    expect(res, "refuse", 409, "phase")
    assert res.reply["op"] == "recheck"
    rig.assert_no_gh()


@pytest.mark.parametrize("status", ["done", "in-progress", "merged", "cancelled", "closed", ""])
def test_C_the_status_rules_are_those_of_advance(rig, status):
    res = rig.run(op_request("recheck", f_status=status))
    expect(res, "refuse", 409, "status")
    rig.assert_no_gh()


@pytest.mark.parametrize("field", ["f_author", "f_turn"])
def test_C_an_empty_turn_or_author_is_refused_as_for_advance(rig, field):
    res = rig.run(op_request("recheck", **{field: ""}))
    assert res.verdict == "refuse", res.reply
    rig.assert_no_gh()


def test_C_the_pool_marker_and_bad_names_are_refused_as_for_advance(rig):
    for over in ({"to": MARKER}, {"f_turn": MARKER}, {"f_participants": ["a,b"]}, {"to": "Upper"}):
        res = rig.run(op_request("recheck", **over))
        expect(res, "refuse", 422)
    rig.assert_no_gh()


def test_C_the_gate_is_handed_peer_by_the_helper_and_advance_is_handed_what_was_sent(rig):
    dump = rig.mark / "phases.json"
    rig.install_gate(extra=(
        "import json as _j\n"
        "_orig_adv = advance_gate\n"
        "def advance_gate(pid, fields, *a, **k):\n"
        f"    open({str(dump)!r}, 'a').write(_j.dumps(fields['phase']) + chr(10))\n"
        "    return _orig_adv(pid, fields, *a, **k)\n"))
    expect(rig.run(op_request("recheck")), "pass", 200)
    expect(rig.run(op_request("advance")), "pass", 200)
    expect(rig.run(op_request("advance", f_phase="fairy")), "refuse", 409)
    assert dump.read_text().split() == ['"peer"', '"peer"', '"fairy"']


@pytest.mark.parametrize("case", sorted(PARITY_CASES))
def test_C_recheck_gives_the_reply_of_advance_except_for_op(rig, case):
    scen, label = PARITY_CASES[case]
    rig.scenario(**scen)
    adv = rig.run(op_request("advance"))
    rig.reset_calls()
    rec = rig.run(op_request("recheck"))
    assert adv.reply is not None and rec.reply is not None, (adv.stderr, rec.stderr)
    assert rec.reply["op"] == "recheck" and adv.reply["op"] == "advance"
    assert reply_without_op(rec) == reply_without_op(adv)
    assert rec.verdict == adv.verdict and rec.code == adv.code
    assert rec.reply["verdict"] in ("pass", "refuse")


def test_C_red_ci_a_stale_approval_and_a_removed_approval_each_refuse_422(rig):
    rig.scenario(merge_state="BLOCKED", runs=_runs(("completed", "failure")))
    expect(rig.run(op_request("recheck")), "refuse", 422, "CI is red")
    rig.scenario(merge_state="CLEAN", runs={"total_count": 0, "workflow_runs": []},
                 reviews=[rv(1, GH_COLLEAGUE, "APPROVED", oid=OLD)])
    res = rig.run(op_request("recheck"))
    expect(res, "refuse", 422, "stale_head")
    rig.scenario(reviews=[rv(1, GH_COLLEAGUE, "APPROVED", ts="2026-10-01T10:00:00Z"),
                          rv(2, GH_COLLEAGUE, "DISMISSED", ts="2026-10-01T11:00:00Z")])
    res = rig.run(op_request("recheck"))
    expect(res, "refuse", 422, "approval check refused")
    rig.scenario(reviews=[])
    expect(rig.run(op_request("recheck")), "refuse", 422, "no_review")


def test_C_the_gate_noop_ticket_is_an_error_for_recheck_too(rig):
    rig.install_gate(extra="def advance_gate(*a, **k):\n    return (None, {'noop': True})\n")
    res = rig.run(op_request("recheck"))
    expect(res, "error", 503, "noop")
    assert res.verdict != "pass"


def test_C_recheck_is_not_the_gates_already_at_merge_answer(rig):
    # A gate handed phase merge unchanged would say "noop" having checked nothing: with red CI
    # the helper must still refuse 422 on CI, and must have read CI.
    rig.scenario(merge_state="BLOCKED", runs=_runs(("completed", "failure")))
    res = rig.run(op_request("recheck"))
    expect(res, "refuse", 422, "CI is red")
    assert rig.calls(), "recheck made no GitHub read"


# ---------------------------------------------------------------------------
# F. review_ci
# ---------------------------------------------------------------------------

CI_SCENARIOS = {
    "green": dict(merge_state="CLEAN"),
    "red": dict(merge_state="BLOCKED", runs=_runs(("completed", "failure"))),
    "pending": dict(merge_state="BLOCKED", runs=_runs(("in_progress", None))),
    "unknown": dict(merge_state="BLOCKED", runs={"total_count": "x"}),
}


@pytest.mark.parametrize("state", sorted(CI_SCENARIOS))
def test_F_each_of_the_four_states_comes_back_as_an_answer_unchanged(rig, state):
    rig.scenario(**CI_SCENARIOS[state])
    res = rig.run(op_request("review_ci"))
    expect(res, "answer", 200)
    assert res.reply["op"] == "review_ci" and res.reply["baton_id"] == "PR-9001"
    assert set(res.reply["result"]) == {"ci"}
    assert set(res.reply["result"]["ci"]) == {"state", "detail"}
    assert res.reply["result"]["ci"]["state"] == state
    assert isinstance(res.reply["result"]["ci"]["detail"], str) and res.reply["result"]["ci"]["detail"]
    # CI only: no review was read, no approval is part of this answer
    assert not any("/reviews" in " ".join(c["argv"]) for c in rig.calls())


@pytest.mark.parametrize("state", sorted(CI_SCENARIOS))
def test_F_the_state_equals_a_direct_call_of_the_gates_reader(rig, monkeypatch, state):
    rig.scenario(**CI_SCENARIOS[state])
    res = rig.run(op_request("review_ci"))
    mod = _fresh_gate()
    monkeypatch.setenv("PATH", str(rig.bin))
    monkeypatch.setenv("ENGRAM_HOME", str(rig.empty))
    monkeypatch.setenv("BATON_POOL_SENTINEL", MARKER)
    assert mod.configure_service_github_identity(environ={"GH_TOKEN": TOKEN}, config_dir=str(rig.empty))
    want_state, want_detail = mod._pr_ci_state("9001", REPO)
    assert res.reply["result"]["ci"] == {"state": want_state, "detail": want_detail}


@pytest.mark.parametrize("bad", ["weird", "", None, 7, "GREEN", ["green"]])
def test_F_a_state_outside_the_four_is_an_error(rig, bad):
    rig.install_gate(extra=f"def _pr_ci_state(*a, **k):\n    return ({bad!r}, 'detail')\n")
    res = rig.run(op_request("review_ci"))
    expect(res, "error", 503)
    assert res.verdict != "answer" and res.reply["result"] == {}


def test_F_a_reader_that_does_not_return_a_pair_is_an_error(rig):
    rig.install_gate(extra="def _pr_ci_state(*a, **k):\n    return 'green'\n")
    expect(rig.run(op_request("review_ci")), "error", 503)
    rig.install_gate(extra="def _pr_ci_state(*a, **k):\n    return ('green', 5)\n")
    expect(rig.run(op_request("review_ci")), "error", 503)


def test_F_the_reader_is_handed_the_number_and_the_repository_of_the_anchor(rig):
    dump = rig.mark / "args.json"
    rig.install_gate(extra=(
        "import json as _j\n"
        "_orig = _pr_ci_state\n"
        "def _pr_ci_state(*a, **k):\n"
        f"    open({str(dump)!r}, 'w').write(_j.dumps({{'a': list(a), 'k': k}}))\n"
        "    return _orig(*a, **k)\n"))
    expect(rig.run(op_request("review_ci")), "answer", 200)
    seen = json.loads(dump.read_text())
    assert sorted(seen["a"] + list(seen["k"].values())) == sorted(["9001", REPO]), seen


# ---------------------------------------------------------------------------
# T. terminal
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("state,word", [("MERGED", "merged"), ("CLOSED", "closed"), ("OPEN", "open")])
def test_T_merged_closed_and_open_are_answers(rig, state, word):
    rig.scenario(pr_state=state)
    res = rig.run(op_request("terminal"))
    expect(res, "answer", 200)
    assert res.reply["result"] == {"state": word}
    assert res.reply["op"] == "terminal"


@pytest.mark.parametrize("scen", [
    dict(state_fail="gh timed out"), dict(pr_state="DRAFT"), dict(pr_state=""), dict(pr_state_body=[]),
    dict(pr_state_body={"state": None}), dict(pr_state_body={"state": 3}), dict(pr_state_body={}),
], ids=["unreadable", "a-state-github-does-not-have", "empty-state", "list-body", "null-state", "int-state",
        "no-state"])
def test_T_unreadable_and_a_state_github_does_not_have_are_errors_never_answers(rig, scen):
    rig.scenario(**scen)
    res = rig.run(op_request("terminal"))
    expect(res, "error", 503)
    assert res.verdict != "answer" and res.reply["result"] == {}
    assert rig.calls(), "the cell never reached gh, so it proved nothing about reading"


def test_T_a_gate_that_says_unknown_is_an_error(rig):
    rig.install_gate(extra="def pr_terminal_state(*a, **k):\n    return 'unknown'\n")
    res = rig.run(op_request("terminal"))
    expect(res, "error", 503)
    rig.install_gate(extra="def pr_terminal_state(*a, **k):\n    return 'weird'\n")
    expect(rig.run(op_request("terminal")), "error", 503)


@pytest.mark.parametrize("scen", [
    dict(pr_state="MERGED"), dict(pr_state="CLOSED"), dict(pr_state="OPEN"), dict(pr_state="merged"),
    dict(pr_state="DRAFT"), dict(pr_state=""), dict(state_fail="boom"), dict(pr_state_body=[]),
    dict(pr_state_body={"state": 3}), dict(pr_state_body={}),
])
def test_T_parity_with_the_boards_pr_state_on_the_same_recorded_gh_answers(rig, monkeypatch, scen):
    rig.scenario(**scen)
    res = rig.run(op_request("terminal"))
    board = _load_board()
    monkeypatch.setenv("PATH", str(rig.bin))
    board_state = board._gh_pr_state("9001", REPO)
    if board_state == "unknown":
        expect(res, "error", 503)
    else:
        expect(res, "answer", 200)
        assert res.reply["result"]["state"] == board_state


def _load_board():
    spec = importlib.util.spec_from_file_location("board_projects_under_test", BOARD_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# I. anchor_check
# ---------------------------------------------------------------------------

PARITY_MAP = {
    "version": 1,
    "map": {"author-agent": ["example-gh-author"], "colleague-agent": [GH_COLLEAGUE],
            "other-agent": ["example-gh-other"], "maint-agent": ["example-gh-maint"]},
    "repos": {"PR": REPO},
}


def _anchor_request(**over):
    return op_request("anchor_check", **over)


def test_I_the_author_is_a_participant_the_colleague_or_unknown_to_the_map_is_a_pass(rig):
    rig.write_map(PARITY_MAP)
    rig.scenario(author="example-gh-author")
    res = rig.run(_anchor_request(f_participants=["author-agent", "colleague-agent"]))
    expect(res, "pass", 200)
    assert res.reply["op"] == "anchor_check"
    assert res.reply["result"] == {"pr": "9001", "repo": REPO, "author_login": "example-gh-author"}
    # only the colleague wrote it, and the colleague is not among the participants
    rig.scenario(author=GH_COLLEAGUE)
    expect(rig.run(_anchor_request(f_participants=["author-agent"])), "pass", 200)
    # a login the map does not know passes
    rig.scenario(author="someone-the-map-does-not-know")
    expect(rig.run(_anchor_request()), "pass", 200)


def test_I_a_mapped_author_who_is_neither_participant_nor_colleague_is_refused_422(rig):
    rig.write_map(PARITY_MAP)
    rig.scenario(author="example-gh-other")
    res = rig.run(_anchor_request())
    expect(res, "refuse", 422, "was opened by GitHub user 'example-gh-other' (other-agent)")
    assert res.reply["result"] == {}
    assert res.message.startswith(f"PR {REPO}#9001 was opened by")


def test_I_the_colleague_counts_even_when_it_is_the_only_one_who_wrote_it_and_is_empty_otherwise(rig):
    rig.write_map(PARITY_MAP)
    rig.scenario(author="example-gh-other")
    expect(rig.run(_anchor_request(f_colleague="other-agent", f_participants=["author-agent"])), "pass", 200)
    expect(rig.run(_anchor_request(f_colleague="", f_participants=["author-agent"])), "refuse", 422)
    expect(rig.run(_anchor_request(f_colleague="", f_participants=["other-agent"])), "pass", 200)


def test_I_the_author_login_comes_back_lower_case(rig):
    rig.write_map(PARITY_MAP)
    rig.scenario(author="Example-GH-Author")
    res = rig.run(_anchor_request())
    expect(res, "pass", 200)
    assert res.reply["result"]["author_login"] == "example-gh-author"


def test_I_an_absent_pr_is_refused_422_and_names_the_pr(rig):
    rig.scenario(identity_fail="GraphQL: Could not resolve to a PullRequest with the number of 9001.")
    res = rig.run(_anchor_request())
    expect(res, "refuse", 422, f"{REPO}#9001")
    assert "does not exist" in res.message
    assert rig.calls()


@pytest.mark.parametrize("fail", ["gh timed out after 15s", "HTTP 502", "authentication required", ""])
def test_I_an_unreadable_pr_is_an_error_503(rig, fail):
    rig.scenario(identity_fail=fail or "x")
    res = rig.run(_anchor_request())
    expect(res, "error", 503)
    assert res.reply["result"] == {}
    assert rig.calls()


def test_I_any_state_the_helper_does_not_know_is_an_error(rig):
    for ret in ("('weird', 'x')", "('exists', None)", "('exists', 5)", "'exists'", "None", "('absent',)"):
        rig.install_gate(extra=f"def _pr_identity(*a, **k):\n    return {ret}\n")
        res = rig.run(_anchor_request())
        assert res.verdict == "error" and res.code == 503, (ret, res.reply)


def test_I_the_author_check_is_the_gates_function_handed_the_baton_as_sent(rig):
    dump = rig.mark / "author-args.json"
    rig.install_gate(extra=(
        "import json as _j\n"
        "def pr_author_refusal(repo, number, login, participants, colleague, login_map):\n"
        f"    open({str(dump)!r}, 'w').write(_j.dumps([repo, number, login, participants, colleague,\n"
        "        sorted(login_map)]))\n"
        "    return 'THE GATE SENTENCE'\n"))
    rig.scenario(author="example-gh-author")
    res = rig.run(_anchor_request(f_participants=["author-agent", "x-agent"], f_colleague="colleague-agent"))
    expect(res, "refuse", 422)
    assert res.message == "THE GATE SENTENCE"
    repo, number, login, parts, colleague, agents = json.loads(dump.read_text())
    assert (repo, number, login, parts, colleague) == (REPO, "9001", "example-gh-author",
                                                       ["author-agent", "x-agent"], "colleague-agent")
    assert agents == ["colleague-agent"]


FORUM_INIT_CHILD = r'''
import json, os, subprocess, sys, tempfile
from pathlib import Path
src, tests_dir, tools_dir = sys.argv[1:4]
sys.path[:0] = [src, tests_dir]
sys.path.append(tools_dir)
cfg = json.loads(sys.stdin.read())
import pytest
from flask import Flask
from forum.tests.auth_plumbing import wrap_client
from test_baton_advance_api import World
mp = pytest.MonkeyPatch()
_real_client = Flask.test_client
mp.setattr(Flask, "test_client", lambda self, *a, **k: wrap_client(_real_client(self, *a, **k)))
real_run = subprocess.run
with tempfile.TemporaryDirectory() as d:
    world = World(Path(d), mp, with_map=False)
    world.app.config["BATON_LOGIN_MAP"] = cfg["map"]
    world.app.config["BATON_LOGIN_MAP_ADMIN_UIDS"] = (os.getuid(),)
    world.app.config["BATON_LOGIN_MAP_TRUST_ANCHOR"] = cfg["anchor"]
    def shim(cmd, *a, **k):
        if cmd and cmd[0] == "gh":
            cmd = [cfg["gh"], *cmd[1:]]
        return real_run(cmd, *a, **k)
    mp.setattr(subprocess, "run", shim)
    out = []
    for i, case in enumerate(cfg["cases"]):
        Path(cfg["scenario"]).write_text(json.dumps(case["scenario"]))
        body = {"agent": case["participants"][0], "project_id": f"PR-{9001 + i}", "title": "t",
                "status": "in-progress", "turn": case["participants"][0], "turn_reason": "r",
                "participants": case["participants"], "colleague": case["colleague"],
                "author": case["participants"][0], "github": f"pr/{cfg['repo']}/{9001 + i}"}
        r = world.client.post("/api/projects", json=body)
        out.append({"status": r.status_code, "error": (r.get_json() or {}).get("error")})
print(json.dumps(out))
'''

PARITY_ANCHOR_CASES = {
    "author_is_a_participant": (dict(author="example-gh-author"), ["author-agent", "maint-agent"], "colleague-agent"),
    "only_the_colleague": (dict(author=GH_COLLEAGUE), ["author-agent", "maint-agent"], "colleague-agent"),
    "mapped_but_not_on_the_baton": (dict(author="example-gh-other"), ["author-agent", "maint-agent"],
                                    "colleague-agent"),
    "login_the_map_does_not_know": (dict(author="someone-unmapped"), ["author-agent", "maint-agent"],
                                    "colleague-agent"),
    "pr_absent": (dict(identity_fail="Could not resolve to a PullRequest"), ["author-agent", "maint-agent"],
                  "colleague-agent"),
    "pr_unreadable": (dict(identity_fail="gh timed out after 15s"), ["author-agent", "maint-agent"],
                      "colleague-agent"),
}


def test_I_parity_the_forums_init_route_and_the_helper_give_the_same_yes_or_no(rig):
    rig.write_map(PARITY_MAP)
    names = sorted(PARITY_ANCHOR_CASES)
    payload = {"map": str(rig.map_path), "anchor": str(rig.root), "gh": str(rig.bin / "gh"),
               "scenario": str(rig.scen), "repo": REPO,
               "cases": [{"scenario": {"head": HEAD, "merge_state": "CLEAN", **PARITY_ANCHOR_CASES[n][0]},
                          "participants": PARITY_ANCHOR_CASES[n][1], "colleague": PARITY_ANCHOR_CASES[n][2]}
                         for n in names]}
    child = subprocess.run(
        [sys.executable, "-I", "-c", FORUM_INIT_CHILD, str(ROOT / "src"), str(ROOT / "src" / "forum" / "tests"),
         str(ROOT / "src" / "engram" / "tools")],
        input=json.dumps(payload), capture_output=True, text=True, cwd=str(ROOT), timeout=180,
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "FORUM_NO_EMBEDDINGS": "1"})
    assert child.returncode == 0, child.stderr[-3000:]
    forum = json.loads(child.stdout.strip().splitlines()[-1])
    answers = {}
    for i, name in enumerate(names):
        scen, parts, colleague = PARITY_ANCHOR_CASES[name]
        rig.scenario(**{"head": HEAD, "merge_state": "CLEAN", "identity_fail": None, **scen})
        number = 9001 + i
        req = op_request("anchor_check", baton_id=f"PR-{number}", f_github=f"pr/{REPO}/{number}",
                         f_participants=parts, f_colleague=colleague)
        res = rig.run(req)
        helper_yes = res.verdict == "pass"
        forum_yes = forum[i]["status"] == 201
        assert helper_yes == forum_yes, (name, res.reply, forum[i])
        if not forum_yes:
            assert res.verdict in ("refuse", "error") and forum[i]["status"] == 422, (name, forum[i])
        answers[name] = helper_yes
    # not vacuous: the table has both answers
    assert set(answers.values()) == {True, False}, answers
    assert answers["mapped_but_not_on_the_baton"] is False and answers["only_the_colleague"] is True


# ---------------------------------------------------------------------------
# N. the id-to-anchor binding, before any GitHub call
# ---------------------------------------------------------------------------

BINDING_OPS = ["review_ci", "anchor_check", "terminal"]


@pytest.mark.parametrize("op", BINDING_OPS)
@pytest.mark.parametrize("what", ["wrong_number", "wrong_repo", "prefix_not_in_the_map"])
def test_N_a_binding_failure_is_a_422_with_zero_gh_calls_and_its_own_reason(rig, op, what):
    if what == "wrong_number":
        req, needle = op_request(op, f_github=f"pr/{REPO}/9002"), "does not match its id"
    elif what == "wrong_repo":
        req, needle = op_request(op, f_github="pr/example-org/other-repo/9001"), "does not match its id"
    else:
        req, needle = op_request(op, baton_id="UNMAPPED-PR-9001"), "no entry in the baton login map"
    res = rig.run(req)
    expect(res, "refuse", 422, needle)
    assert res.reply["op"] == op and res.reply["result"] == {}
    rig.assert_no_gh()


@pytest.mark.parametrize("op", BINDING_OPS)
def test_N_the_baton_id_must_carry_a_number(rig, op):
    res = rig.run(op_request(op, baton_id="PR-abc"))
    expect(res, "refuse", 422, "carries no PR number")
    rig.assert_no_gh()


@pytest.mark.parametrize("op", BINDING_OPS)
@pytest.mark.parametrize("how", ["missing", "group_writable", "symlink", "no_admin_uid"])
def test_N_a_login_map_that_does_not_load_is_a_503_with_zero_gh_calls(rig, op, how):
    extra = {}
    if how == "missing":
        rig.map_path.unlink()
    elif how == "group_writable":
        os.chmod(rig.map_path, 0o664)
    elif how == "symlink":
        real = rig.cfg / "real-map.json"
        rig.map_path.rename(real)
        rig.map_path.symlink_to(real)
    else:
        extra = {"--login-map-admin-uid": None}
    res = rig.run(op_request(op), **extra)
    expect(res, "error", 503, "login map")
    assert res.reply["result"] == {}
    rig.assert_no_gh()


@pytest.mark.parametrize("op", BINDING_OPS)
def test_N_the_binding_is_checked_against_the_map_the_unit_names_not_the_request(rig, op):
    # The same request passes when the map holds the prefix and is refused when it does not.
    ok = rig.run(op_request(op))
    assert ok.verdict in ("pass", "answer"), ok.reply
    rig.write_map({"version": 1, "map": {"colleague-agent": [GH_COLLEAGUE]}, "repos": {"OTHER": REPO}})
    rig.reset_calls()
    res = rig.run(op_request(op))
    expect(res, "refuse", 422, "no entry in the baton login map")
    rig.assert_no_gh()


@pytest.mark.parametrize("op", BINDING_OPS)
def test_N_a_repository_the_map_gives_in_another_case_still_binds(rig, op):
    rig.write_map({"version": 1, "map": {"colleague-agent": [GH_COLLEAGUE]},
                   "repos": {"PR": "Example-Org/Example-Repo"}})
    res = rig.run(op_request(op, f_github=f"pr/{REPO}/9001"))
    assert res.verdict in ("pass", "answer"), res.reply


@pytest.mark.parametrize("op", BINDING_OPS)
def test_N_every_gh_call_comes_after_the_binding(rig, op):
    # With a good binding the reads are made; with a bad one none is: the order is observable.
    rig.run(op_request(op))
    assert rig.calls()
    rig.reset_calls()
    rig.run(op_request(op, f_github=f"pr/{REPO}/9002"))
    rig.assert_no_gh()


@pytest.mark.parametrize("op", ["advance", "recheck"])
def test_N_for_advance_and_recheck_the_binding_stays_the_shared_gates_own_422(rig, op):
    res = rig.run(op_request(op, f_github=f"pr/{REPO}/9002"))
    expect(res, "refuse", 422, "does not match its id")
    rig.assert_no_gh()
    rig.map_path.unlink()
    res = rig.run(op_request(op))
    expect(res, "refuse", 422, "baton login map")


# ---------------------------------------------------------------------------
# The anchor form, the tokens and the locks, for the new operations
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("op", NEW_GITHUB_OPS)
@pytest.mark.parametrize("anchor", ["", "project/12", "pr/9001", "pr/o/r/x", "x"])
def test_B_the_new_operations_take_only_a_qualified_pr_anchor_before_the_token_step(rig, op, anchor):
    (rig.creds / "gh-token").unlink()
    os.chmod(rig.bin, 0o775)
    res = rig.run(op_request(op, f_github=anchor))
    expect(res, "refuse", 422, "github anchor")
    rig.assert_no_gh()


@pytest.mark.parametrize("op", NEW_GITHUB_OPS)
def test_B_the_token_and_path_checks_apply_to_each_new_github_operation(rig, op):
    os.chmod(rig.bin, 0o775)
    expect(rig.run(op_request(op)), "error", 503, "PATH directory")
    os.chmod(rig.bin, 0o755)
    (rig.creds / "gh-token").unlink()
    expect(rig.run(op_request(op)), "error", 503, "GitHub token")
    rig.assert_no_gh()


@pytest.mark.parametrize("op", NEW_GITHUB_OPS)
def test_B_a_refusal_made_while_validating_names_the_operation_and_baton(rig, op):
    req = op_request(op)
    req["fields"]["extra"] = "x"
    res = rig.run(req)
    expect(res, "refuse", 422)
    assert res.reply["op"] == op and res.reply["baton_id"] == "PR-9001"


@pytest.mark.parametrize("op", LOCK_OPS)
def test_H3_the_new_operations_take_the_single_flight_lock_too(rig, op):
    held = Held(rig, op_request(op))
    try:
        res = rig.run(op_request(op))
        expect(res, "refuse", 409, "already running")
        assert res.reply["op"] == op and res.reply["baton_id"] == "PR-9001"
    finally:
        done = held.release()
    assert done.verdict in ("pass", "answer"), done.reply


def test_H3_the_lock_name_holds_the_operation_so_an_advance_and_a_recheck_run_together(rig):
    held = Held(rig, op_request("advance"))
    try:
        res = rig.run(op_request("recheck"))
        expect(res, "pass", 200)                  # not "already running": it is another operation
        assert held.proc.p.poll() is None
        assert len(lock_files(rig)) == 2
    finally:
        done = held.release()
    expect(done, "pass", 200)


@pytest.mark.parametrize("first,second", [("advance", "review_ci"), ("review_ci", "terminal"),
                                          ("terminal", "anchor_check"), ("recheck", "advance")])
def test_H3_two_different_operations_on_one_baton_run_together(rig, first, second):
    held = Held(rig, op_request(first))
    try:
        res = rig.run(op_request(second))
        assert res.verdict in ("pass", "answer"), res.reply
    finally:
        held.release()


def test_H3_the_lock_is_per_baton_for_the_new_operations_too(rig):
    held = Held(rig, op_request("review_ci"))
    try:
        res = rig.run(op_request("review_ci", baton_id="PR-9002", f_github=f"pr/{REPO}/9002"))
        expect(res, "answer", 200)
    finally:
        held.release()


# ---------------------------------------------------------------------------
# G.e and P.e for the new names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", GATE_NAMES_ALL)
@pytest.mark.parametrize("op", ALL_OPS)
def test_G_e_a_module_lacking_any_of_the_thirteen_names_is_refused_for_every_operation(rig, name, op):
    rig.install_gate(drop_name=name)
    res = rig.run(op_request(op))
    expect(res, "error", 503, "gate module lacks")
    assert name in res.message
    assert res.reply["result"] == {}
    rig.assert_no_gh()


@pytest.mark.parametrize("op", ["review_ci", "anchor_check", "terminal", "classify"])
def test_P_e_no_noop_verdict_and_no_pass_from_a_fact_operation(rig, op):
    res = rig.run(op_request(op))
    assert res.verdict == WORDS[op]
    assert res.verdict != "noop"


# ---------------------------------------------------------------------------
# D. cleaning, for the new operations' strings
# ---------------------------------------------------------------------------

def test_D_ci_detail_of_review_ci_arrives_cleaned_and_cut(rig):
    rig.install_gate(extra=(
        "def _pr_ci_state(*a, **k):\n"
        "    return ('green', 'bad\\x00\\x1b[31m\\u202e\\u200b' + 'x' * 5000)\n"))
    res = rig.run(op_request("review_ci"))
    expect(res, "answer", 200)
    detail = res.reply["result"]["ci"]["detail"]
    assert "\x00" not in detail and "\x1b" not in detail and "\u202e" not in detail and "\u200b" not in detail
    assert detail.startswith("bad[31mx") and len(detail) == 2000
    assert "\\u202e" not in res.raw.decode()


def test_D_the_author_login_of_anchor_check_arrives_cleaned(rig):
    rig.scenario(author="ab\u202ecd\x07ef\u200bgh")
    res = rig.run(op_request("anchor_check"))
    expect(res, "pass", 200)
    assert res.reply["result"]["author_login"] == "abcdefgh"
    assert "\\u202e" not in res.raw.decode()


def test_D_a_warning_and_ci_detail_of_recheck_arrive_cleaned_and_cut(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1', 'repo': 'o/r',\n"
        "        'ci': {'state': 'green', 'detail': 'bad\\x00\\x1b[31m\\u202e' + 'x' * 5000},\n"
        "        'approval': {'state': 'approved_current', 'detail': 'ok\\nline\\u202e'},\n"
        "        'warnings': ['w\\x07\\u202e' + 'y' * 3000]})\n"))
    res = rig.run(op_request("recheck"))
    expect(res, "pass", 200)
    r = res.reply["result"]
    assert "\x00" not in r["ci"]["detail"] and len(r["ci"]["detail"]) == 2000
    assert r["approval"]["detail"] == "ok line"
    assert len(r["warnings"][0]) == 2000 and "\x07" not in r["warnings"][0]
    assert "\u202e" not in json.dumps(r, ensure_ascii=False)


def test_D_a_refusal_message_of_the_new_operations_is_cleaned_and_cut(rig):
    rig.install_gate(extra=(
        "def pr_author_refusal(*a, **k):\n"
        "    return 'bad\\x00\\u202e' + 'z' * 5000\n"))
    rig.write_map(PARITY_MAP)
    rig.scenario(author="example-gh-other")
    res = rig.run(op_request("anchor_check"))
    expect(res, "refuse", 422)
    assert "\x00" not in res.message and "\u202e" not in res.message and len(res.message) == 2000


def test_D_a_cleaned_reply_over_32_kib_is_the_fixed_error_for_the_new_operations(rig):
    rig.install_gate(extra=(
        "def advance_gate(*a, **k):\n"
        "    return (None, {'noop': False, 'anchor': 'pr/o/r/1', 'colleague': 'c', 'pr': '1',\n"
        "        'repo': 'o/r', 'ci': {'state': 'green', 'detail': 'd'},\n"
        "        'approval': {'state': 'approved_current', 'detail': 'd'},\n"
        "        'warnings': ['w' * 2000 for _ in range(20)]})\n"))
    res = rig.run(op_request("recheck"))
    expect(res, "error", 503, FIXED_ERROR)


def test_D_a_token_hidden_by_zero_width_characters_is_a_leak_in_every_new_result(rig):
    seen = ("_seen = []\n"
            "_orig_cfg = configure_service_github_identity\n"
            "def configure_service_github_identity(environ=None, config_dir=None):\n"
            "    _seen.append(environ['GH_TOKEN'])\n"
            "    return _orig_cfg(environ=environ, config_dir=config_dir)\n")
    variants = {
        "review_ci": "def _pr_ci_state(*a, **k):\n    return ('green', '\\u200b'.join(_seen[0]))\n",
        "anchor_check": "def _pr_identity(*a, **k):\n    return ('exists', '\\u200b'.join(_seen[0]))\n",
    }
    for op, code in variants.items():
        rig.install_gate(extra=seen + code)
        res = rig.run(op_request(op))
        expect(res, "error", 503, FIXED_ERROR)
        no_token_anywhere(res)


# ---------------------------------------------------------------------------
# What each new operation reads, and nothing else
# ---------------------------------------------------------------------------

def test_B_the_new_operations_never_read_what_they_do_not_need(rig):
    # review_ci reads CI only; anchor_check the PR's identity only; terminal its state only.
    wanted = {"review_ci": "mergeStateStatus,headRefOid", "anchor_check": "number,author", "terminal": "state"}
    for op, field in wanted.items():
        rig.reset_calls()
        rig.run(op_request(op))
        calls = rig.calls()
        assert calls, op
        for c in calls:
            argv = c["argv"]
            assert not any("/reviews" in a for a in argv), (op, argv)
            if op == "review_ci" and argv[0] == "api":
                continue                                  # the workflow-runs read of the same CI question
            assert argv[:2] == ["pr", "view"] and argv[argv.index("--json") + 1] == field, (op, argv)


# ---------------------------------------------------------------------------
# Round 2: the secret check reads every string BEFORE the cut (in-process cells on build_reply)
# ---------------------------------------------------------------------------

_CUT = 2000
_SECRET = "ghp_SYNTHETIC_round2_secret_ABCDEFGH"


def _reply_for(secret_text_result=None, message="", secret=_SECRET):
    """build_reply on a fresh module with `secret` registered. Returns (reply dict, verdict, code)."""
    mod = _load_helper_module()
    mod._SECRETS.append(secret)
    ctx = mod.Context()
    ctx.op, ctx.baton_id = "terminal", "PR-1"
    outcome = (mod.Refusal(422, message) if message else mod.Yes(secret_text_result or {}))
    data, verdict, code = mod.build_reply(ctx, outcome)
    return json.loads(data.decode("ascii")), verdict, code, mod, ctx, outcome


def _is_fixed_error(reply, verdict, code):
    return (verdict, code, reply["verdict"], reply["code"], reply["message"], reply["result"]) == (
        "error", 503, "error", 503, FIXED_ERROR, {})


def _where_to_put(kind, text):
    if kind == "result_value":
        return {"result": {"state": "merged", "detail": text}}
    if kind == "nested_value":
        return {"result": {"a": [{"b": {"c": [text]}}]}}
    if kind == "dict_key":
        return {"result": {"x": {text: "v"}}}
    raise AssertionError(kind)


_SPOTS = ["result_value", "nested_value", "dict_key"]


@pytest.mark.parametrize("spot", _SPOTS)
def test_R2_a_secret_that_straddles_the_cut_is_the_fixed_error(spot):
    text = "x" * (_CUT - 10) + _SECRET + "tail"          # only the first 10 characters of the secret would survive
    reply, verdict, code, *_ = _reply_for(_where_to_put(spot, text)["result"])
    assert _is_fixed_error(reply, verdict, code)


@pytest.mark.parametrize("spot", _SPOTS)
def test_R2_a_secret_wholly_past_the_cut_is_the_fixed_error(spot):
    text = "x" * (_CUT + 50) + _SECRET                    # the cut would drop it entirely
    reply, verdict, code, *_ = _reply_for(_where_to_put(spot, text)["result"])
    assert _is_fixed_error(reply, verdict, code)


def test_R2_a_secret_in_the_message_past_the_cut_is_the_fixed_error():
    reply, verdict, code, *_ = _reply_for(message="y" * (_CUT + 5) + _SECRET)
    assert _is_fixed_error(reply, verdict, code)


@pytest.mark.parametrize("spot", _SPOTS)
@pytest.mark.parametrize("sep", ["\u200b", "\u00ad", "\u202e"])
def test_R2_a_secret_split_by_a_removed_character_is_the_fixed_error(spot, sep):
    text = "z" * (_CUT + 30) + sep.join(_SECRET)          # split, AND past the cut: both rules at once
    reply, verdict, code, *_ = _reply_for(_where_to_put(spot, text)["result"])
    assert _is_fixed_error(reply, verdict, code)


def test_R2_a_secret_split_by_a_newline_is_not_rebuilt_and_never_shows():
    # A newline becomes a space, so removal does not rebuild the secret: the reply is then not a
    # leak. Whatever the verdict, the secret itself is nowhere in the bytes.
    text = _SECRET[:8] + "\n" + _SECRET[8:]
    reply, verdict, code, *_ = _reply_for({"detail": text})
    assert _SECRET not in json.dumps(reply)


def test_R2_a_string_without_a_secret_is_cleaned_and_cut_as_before():
    plain = "".join(chr(ord("a") + i % 26) for i in range(2500))
    reply, verdict, code, *_ = _reply_for({"detail": plain, "other": "a\u200bb\nc"})
    assert (verdict, code) == ("answer", 200)
    assert reply["result"]["detail"] == plain[:_CUT] and len(reply["result"]["detail"]) == _CUT
    assert reply["result"]["other"] == "ab c"


def test_R2_the_whole_reply_check_stays_for_the_secret_and_for_the_size():
    reply, verdict, code, *_ = _reply_for({"detail": "see " + _SECRET})
    assert _is_fixed_error(reply, verdict, code)
    big = {"rows": ["q" * _CUT for _ in range(20)]}       # each string within the cut, the reply over 32 KiB
    reply, verdict, code, *_ = _reply_for(big)
    assert _is_fixed_error(reply, verdict, code)


@pytest.mark.parametrize("spot", _SPOTS)
def test_R2_the_journal_line_never_carries_the_secret(spot, capsys):
    text = "x" * (_CUT - 10) + _SECRET
    result = _where_to_put(spot, text)["result"]
    mod = _load_helper_module()
    mod._SECRETS.append(_SECRET)
    ctx = mod.Context()
    ctx.op, ctx.baton_id = "terminal", "PR-1"
    a, b = socket.socketpair()
    try:
        mod.send_reply(a, ctx, mod.Yes(result))
        sent = b.recv(65536).decode("ascii")
    finally:
        a.close()
        b.close()
    err = capsys.readouterr().err
    assert _SECRET not in err and _SECRET[:10] not in err
    assert "verdict=error code=503" in err
    assert _SECRET not in sent and json.loads(sent)["message"] == FIXED_ERROR
