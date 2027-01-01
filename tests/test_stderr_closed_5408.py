"""A hook started with stderr closed answers with a clean stdout (#5408).

With descriptor 2 closed at start, ``sys.stderr`` is None and ``print(x, file=sys.stderr)`` writes to
STDOUT, which is a hook's response. ``_hooklib.ensure_stderr()`` runs once at import and gives the process a
stderr on the null device. Every subprocess here really has the descriptors closed, and every one gets a
temporary HOME and ENGRAM_HOME; the only server is a loopback stub and no daemon is started.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs preexec_fn to close descriptors")

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
HOOKS_DIR = SRC / "hooks" / "claude"
AGY_HOOK = SRC / "hooks" / "antigravity" / "engram-agy-model-record.py"
HOOKS_JSON = json.loads((SRC / "hooks" / "hooks.json").read_text(encoding="utf-8"))


def _hook_events() -> dict:
    """Python hook file name -> the first event hooks.json registers it under."""
    found: dict = {}
    for event, groups in HOOKS_JSON["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                for name in re.findall(r"/hooks/([\w.-]+\.py)", hook["command"]):
                    found.setdefault(name, event)
    return found


HOOK_EVENTS = _hook_events()

# Hooks that never import _hooklib, with the reason that makes that safe.
NO_STEP_NEEDED = {
    # no stderr write at all and only json / re / sys are imported
    "engram-bash-pipe-exit-warn.py",
}

PAYLOADS = {
    "SessionStart": {"source": "startup"},
    "UserPromptSubmit": {"prompt": "please run the tests"},
    "PreToolUse": {"tool_name": "Bash", "tool_input": {"command": "pytest -n 4 | tail -3"}},
    "PostCompact": {"trigger": "manual"},
    "Stop": {"stop_hook_active": False, "last_assistant_message": "done"},
}

DEAD_FORUM = "http://127.0.0.1:9"


def _payload(event: str, **extra) -> str:
    body = {"session_id": "s5408", "transcript_path": "/nonexistent/s5408.jsonl", "hook_event_name": event}
    body.update(PAYLOADS[event])
    body.update(extra)
    return json.dumps(body)


def _env(tmp_path: Path, name: str = "seat", config: dict | None = None, **extra) -> dict:
    home = tmp_path / name
    engram_home = home / ".engram"
    engram_home.mkdir(parents=True)
    cfg = {"agent_name": "tester", "forum": {"url": DEAD_FORUM}}
    cfg.update(config or {})
    (engram_home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "ENGRAM_HOME": str(engram_home),
        "AGENTS_SHARED_DIR": str(home / "shared"),
        "INTER_AGENT_DIR": str(home / "shared" / "inter-agent"),
        "FORUM_URL": DEAD_FORUM,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra)
    return env


def _closer(fds):
    def close():
        for fd in fds:
            os.close(fd)
    return close


def _run(argv, env, tmp_path, stdin="", closed=(2,)):
    return subprocess.run(
        [sys.executable, *argv],
        input=None if 0 in closed else stdin,
        stdout=None if 1 in closed else subprocess.PIPE,
        stderr=None if 2 in closed else subprocess.PIPE,
        preexec_fn=_closer(closed) if closed else None,
        env=env, cwd=str(tmp_path), text=True, timeout=60,
    )


def _assert_clean(stdout: str):
    """Empty, or exactly one JSON value."""
    if stdout.strip():
        json.loads(stdout)


# --------------------------------------------------------------------------
# The contract of ensure_stderr()
# --------------------------------------------------------------------------

_PRELUDE = f"""
import json, os, sys
sys.path.insert(0, {str(HOOKS_DIR)!r})
report_path = sys.argv[1]
def is_open(fd):
    try:
        os.fstat(fd)
        return True
    except OSError:
        return False
def open_fds():
    return [fd for fd in range(256) if is_open(fd)]
def is_null(fd):
    return os.fstat(fd).st_rdev == os.stat(os.devnull).st_rdev
def report(**kw):
    with open(report_path, "w") as fh:
        json.dump(kw, fh)
"""


def _child(tmp_path: Path, body: str, closed=(2,)):
    report = tmp_path / "report.json"
    proc = _run(["-c", _PRELUDE + body, str(report)], _env(tmp_path), tmp_path, closed=closed)
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    return json.loads(report.read_text()), proc


def test_stderr_present_is_left_alone(tmp_path):
    got, proc = _child(tmp_path, """
import _hooklib
before = sys.stderr
probe = os.dup(0); os.close(probe)
_hooklib.ensure_stderr()
after = os.dup(0); os.close(after)
report(same=sys.stderr is before and before is sys.__stderr__, opened_nothing=probe == after)
""", closed=())
    assert got == {"same": True, "opened_nothing": True}
    assert proc.stdout == "" and proc.stderr == ""


def test_free_descriptor_2_becomes_the_null_device(tmp_path):
    got, proc = _child(tmp_path, """
assert sys.stderr is None and not is_open(2)
before = open_fds()
import _hooklib
new = sorted(set(open_fds()) - set(before))
print("lost", file=sys.stderr)
sys.stderr.flush()
report(null=is_null(2), fileno=sys.stderr.fileno(), inheritable=os.get_inheritable(2), new=new)
""")
    assert got == {"null": True, "fileno": 2, "inheritable": True, "new": [2]}
    assert proc.stdout == ""


def test_descriptor_2_in_use_is_not_touched(tmp_path):
    target = tmp_path / "on-two"
    got, proc = _child(tmp_path, f"""
assert sys.stderr is None and not is_open(2)
fd = os.open({str(target)!r}, os.O_WRONLY | os.O_CREAT, 0o600)
assert fd == 2
os.write(2, b"before;")
before = open_fds()
import _hooklib
new = sorted(set(open_fds()) - set(before))
print("lost", file=sys.stderr)
sys.stderr.flush()
os.write(2, b"after")
fd = sys.stderr.fileno()
report(fileno=fd, null=is_null(fd), inheritable=os.get_inheritable(fd), new=new)
""")
    assert target.read_bytes() == b"before;after"
    assert got["fileno"] > 2 and got["null"] is True
    assert got["inheritable"] is False and got["new"] == [got["fileno"]]
    assert proc.stdout == ""


def test_surrogate_escaped_text_never_raises(tmp_path):
    got, proc = _child(tmp_path, """
import _hooklib
raised = None
try:
    print("\\udcff\\ud800", file=sys.stderr)
    sys.stderr.flush()
except Exception as exc:
    raised = type(exc).__name__
report(raised=raised)
""")
    assert got == {"raised": None}
    assert proc.stdout == ""


@pytest.mark.parametrize("closed", [(0, 2), (1, 2), (0, 1, 2)])
def test_null_device_never_lands_on_0_or_1(tmp_path, closed):
    got, _ = _child(tmp_path, """
import _hooklib
state = [is_open(0), is_open(1), is_null(2), sys.stderr.fileno(), os.get_inheritable(2)]
report(state=state)
""", closed=closed)
    assert got["state"] == [0 not in closed, 1 not in closed, True, 2, True]


def test_descriptor_2_in_use_with_0_and_1_closed(tmp_path):
    target = tmp_path / "on-two"
    got, _ = _child(tmp_path, f"""
fd = os.open({str(target)!r}, os.O_WRONLY | os.O_CREAT, 0o600)
os.dup2(fd, 2); os.close(fd)
import _hooklib
print("lost", file=sys.stderr)
sys.stderr.flush()
state = [is_open(0), is_open(1), sys.stderr.fileno()]
report(state=state, inheritable=os.get_inheritable(sys.stderr.fileno()))
""", closed=(0, 1, 2))
    assert got["state"][:2] == [False, False] and got["state"][2] > 2
    assert got["inheritable"] is False
    assert target.read_bytes() == b""


def test_unopenable_null_device_never_raises(tmp_path):
    got, proc = _child(tmp_path, """
os.devnull = "/nonexistent/null"
import _hooklib
_hooklib.ensure_stderr()
report(none=sys.stderr is None, two_open=is_open(2))
""")
    assert got == {"none": True, "two_open": False}
    assert proc.stdout == ""


# 0 is closed, so the dup loop runs; with (0, 2) stdout is open and would show a stray print.
@pytest.mark.parametrize("closed", [(0, 2), (0, 1, 2)])
@pytest.mark.parametrize("error", ["OSError", "RuntimeError"])
@pytest.mark.parametrize("step", ["dup", "set_inheritable", "fdopen"])
def test_failing_step_after_open_leaves_nothing_open(tmp_path, step, error, closed):
    got, proc = _child(tmp_path, f"""
calls = []
real = os.{step}
def fail(*a, **k):
    calls.append(1)
    raise {error}("injected")
before = open_fds()
os.{step} = fail
import _hooklib
os.{step} = real
new = sorted(set(open_fds()) - set(before))
report(calls=len(calls), none=sys.stderr is None, new=new)
""", closed=closed)
    assert got == {"calls": 1, "none": True, "new": []}
    assert not proc.stdout


def test_failing_close_in_the_cleanup_never_raises(tmp_path):
    got, proc = _child(tmp_path, """
calls = []
real = os.close
def fail(fd):
    calls.append(fd)
    raise OSError("injected")
os.close = fail
import _hooklib
os.close = real
report(calls=calls, fileno=sys.stderr.fileno())
""", closed=(0, 2))
    assert got == {"calls": [0], "fileno": 2}
    assert proc.stdout == ""


# --------------------------------------------------------------------------
# Every hook in hooks.json
# --------------------------------------------------------------------------

# Runs a hook as __main__ and records every print() and every `engram*` import made while sys.stderr
# was still None, and whether it was still None at the end.
_PROBE = """
import builtins, json, os, runpy, sys
hook, report = sys.argv[1], sys.argv[2]
sys.argv = [hook]
sys.path[0] = os.path.dirname(hook)
early, real_print = [], builtins.print
def probe_print(*a, **k):
    if sys.stderr is None:
        early.append("print")
    real_print(*a, **k)
class Finder:
    def find_spec(self, name, path=None, target=None):
        if sys.stderr is None and name.startswith("engram"):
            early.append(name)
        return None
builtins.print = probe_print
sys.meta_path.insert(0, Finder())
try:
    runpy.run_path(hook, run_name="__main__")
except SystemExit:
    pass
finally:
    with open(report, "w") as fh:
        json.dump({"early": early, "none_at_end": sys.stderr is None}, fh)
"""


def test_hooks_json_lists_python_hooks():
    assert "engram-session-start-hook.py" in HOOK_EVENTS and len(HOOK_EVENTS) >= 20


@pytest.mark.parametrize("hook", sorted(HOOK_EVENTS))
def test_hook_with_closed_stderr_answers_cleanly(tmp_path, hook):
    proc = _run([str(HOOKS_DIR / hook)], _env(tmp_path), tmp_path, stdin=_payload(HOOK_EVENTS[hook]))
    assert proc.returncode == 0, (proc.returncode, proc.stdout)
    _assert_clean(proc.stdout)


@pytest.mark.parametrize("hook", sorted(set(HOOK_EVENTS) - NO_STEP_NEEDED))
def test_hook_runs_the_step_before_it_prints_or_imports_engram(tmp_path, hook):
    report = tmp_path / "report.json"
    _run(["-c", _PROBE, str(HOOKS_DIR / hook), str(report)], _env(tmp_path), tmp_path,
         stdin=_payload(HOOK_EVENTS[hook]))
    got = json.loads(report.read_text())
    assert (got["early"], got["none_at_end"]) == ([], False)


# --------------------------------------------------------------------------
# A real stderr line, forced: seen with stderr open, absent from stdout with it closed
# --------------------------------------------------------------------------

def _no_sqlite_vec(tmp_path: Path) -> str:
    stub = tmp_path / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "sqlite_vec.py").write_text("raise ImportError('not installed')\n")
    return str(stub)


def _lesson_db(engram_home: str):
    conn = sqlite3.connect(os.path.join(engram_home, "knowledge.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, is_current INTEGER, memory_status TEXT,"
        " metadata TEXT, claim TEXT, recall_summary TEXT)"
    )
    conn.execute(
        "INSERT INTO nodes VALUES ('lesson-one', 'lesson', 1, 'active', ?, 'look before pushing', NULL)",
        (json.dumps({"situation_pattern": "git push"}),),
    )
    conn.commit()
    conn.close()


def test_lesson_hook_without_sqlite_vec(tmp_path):
    hook = str(HOOKS_DIR / "engram-lesson-tripwire-hook.py")
    stdin = _payload("PreToolUse", tool_input={"command": "git push origin x"})
    runs = {}
    for name, closed in (("open", ()), ("closed", (2,))):
        env = _env(tmp_path, name, PYTHONPATH=_no_sqlite_vec(tmp_path))
        _lesson_db(env["ENGRAM_HOME"])
        runs[name] = _run([hook], env, tmp_path, stdin=stdin, closed=closed)
    assert "sqlite-vec unavailable" in runs["open"].stderr
    answer = json.loads(runs["closed"].stdout)
    assert "look before pushing" in answer["hookSpecificOutput"]["additionalContext"]


def test_session_start_hook_line(tmp_path):
    hook = str(HOOKS_DIR / "engram-session-start-hook.py")
    runs = {}
    for name, closed in (("open", ()), ("closed", (2,))):
        env = _env(tmp_path, name)
        os.chmod(env["ENGRAM_HOME"], 0o755)  # loose, so the hook tightens it and says so on stderr
        runs[name] = _run([hook], env, tmp_path, stdin=_payload("SessionStart"), closed=closed)
    assert "data home permissions tightened" in runs["open"].stderr
    assert "additionalContext" in json.loads(runs["closed"].stdout)["hookSpecificOutput"]


class _NoDMs(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"updates": [], "as_of": 7}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_inter_agent_prompt_hook_line(tmp_path):
    """A prompt hook that goes through _prompthooklib: the cursor write fails and says so."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _NoDMs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://127.0.0.1:%d" % server.server_address[1]
        hook = str(HOOKS_DIR / "engram-inter-agent-prompt-hook.py")
        runs = {}
        for name, closed in (("open", ()), ("closed", (2,))):
            env = _env(tmp_path, name, config={"forum": {"url": url}}, FORUM_URL=url)
            os.mkdir(os.path.join(env["ENGRAM_HOME"], "inter-agent-surfaced-cursor.txt"))
            runs[name] = _run([hook], env, tmp_path, stdin=_payload("UserPromptSubmit"), closed=closed)
    finally:
        server.shutdown()
        server.server_close()
    assert "cursor write failed" in runs["open"].stderr
    assert runs["closed"].stdout == ""


def test_forum_prompt_hook_line_from_prompthooklib(tmp_path):
    hook = str(HOOKS_DIR / "engram-forum-prompt-hook.py")
    runs = {}
    for name, closed in (("open", ()), ("closed", (2,))):
        env = _env(tmp_path, name, config={"comms_surface": "carrier-pigeon"})
        runs[name] = _run([hook], env, tmp_path, stdin=_payload("UserPromptSubmit"), closed=closed)
    assert "is not a recognized value" in runs["open"].stderr
    _assert_clean(runs["closed"].stdout)


# --------------------------------------------------------------------------
# The antigravity hook
# --------------------------------------------------------------------------

def test_antigravity_hook_answers_with_a_refused_write(tmp_path):
    """A creating call with no ENGRAM home: one stderr line, and the answer is still exactly {}."""
    payload = json.dumps({"toolCall": {"name": "mcp_engram_engram_add_observation", "args": {}}})
    probe = json.dumps({"toolCall": {"name": "call_mcp_tool", "args": {
        "ServerName": "engram", "ToolName": "engram_add_observation"}}})
    seen = False
    for n, stdin in enumerate((payload, probe)):
        runs = {}
        for name, closed in (("open", ()), ("closed", (2,))):
            env = _env(tmp_path, f"{name}{n}")
            env["ENGRAM_HOME"] = str(tmp_path / "no-such-home")
            runs[name] = _run([str(AGY_HOOK)], env, tmp_path, stdin=stdin, closed=closed)
        assert runs["closed"].returncode == 0
        assert runs["closed"].stdout == "{}\n"
        seen = seen or "not written" in runs["open"].stderr
    assert seen, "neither payload reached the stderr line"
