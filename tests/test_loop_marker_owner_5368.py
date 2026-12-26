"""The loop marker belongs to one session: verbs, one lock, and the shipped texts [engram 5368].

Contract of ``tools/loop_marker_set.py`` (each group of tests is one clause):
  1  ``ownership(marker, session_id)`` answers mine / other / unsure.
  2  set, start, claim, remove and show against mine, unsure and other; a refusal changes nothing.
  3  check, change and write are one critical section: a claim is never lost.
  4  two ``start`` at once: exactly one wins.
  5  the lock is a 0700 directory of its own; waiting is bounded; a dead holder blocks nobody.
  6  claim changes the owner and the record only.
  7  broken JSON, FIFO, directory and symlink, per verb.
 10  [engram 5431] one table: what is at the marker path, against every verb.
  8  no shipped block writes or removes the marker by hand (default-deny).
  9  the shipped blocks run as printed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import test_loop_marker_set_4025 as scan

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
HELPER = SRC / "tools" / "loop_marker_set.py"
SKILLS = SRC / "skills" / "claude"
BOOT = REPO / "deploy" / "autostart"

ME, THEM = "session-me-0001", "session-them-0002"
OLD_MTIME = 1_700_000_000
OLD_STAMP = "2023-11-14T22:13:20Z"
BASE = {"kind": "loop", "state": "old", "cadence_seconds": 900, "zeta": [1, 2]}


def _env(home, sid=ME):
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "ENGRAM_HOME": str(home)}
    if sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    return env


def _run(home, *args, sid=ME, stdin="", helper=HELPER, timeout=30):
    """One tool call.  CLAUDE_CODE_SESSION_ID is set or absent on purpose in every call."""
    return subprocess.run([sys.executable, "-I", str(helper), *args], env=_env(home, sid), input=stdin,
                          capture_output=True, text=True, timeout=timeout, cwd=str(home))


def _home(tmp_path, name="eg"):
    home = tmp_path / name
    home.mkdir()
    return home


def _seed(home, owner=None, raw=None, **extra):
    data = dict(BASE, **extra)
    if owner is not None:
        data["owner_session"] = owner
    marker = home / "loop-mode.json"
    marker.write_text(raw if raw is not None else json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(marker, 0o660)
    os.utime(marker, (OLD_MTIME, OLD_MTIME))
    return marker


def _data(home):
    return json.loads((home / "loop-mode.json").read_text(encoding="utf-8"))


def _snapshot(home):
    """Listing apart from the lock directory, and bytes / mode / mtime of the marker."""
    marker = home / "loop-mode.json"
    listing = sorted(n for n in os.listdir(home) if n != "loop-mode.lockdir")
    st = marker.lstat()
    body = marker.read_bytes() if stat.S_ISREG(st.st_mode) else None
    return listing, body, st.st_mode, st.st_mtime_ns


def _assert_refusal(r):
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert r.stdout == ""
    assert len(r.stderr.strip().split("\n")) == 1, r.stderr
    assert r.stderr.startswith("loop_marker_set: "), r.stderr


def _assert_ok(r):
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    assert r.stdout.startswith("loop_marker_set: ") and r.stdout.count("\n") == 1, r.stdout


START_JSON = json.dumps({"kind": "heartbeat", "topic": "t"})


# --- 1: ownership -----------------------------------------------------------------------

def _ownership():
    import importlib.util
    spec = importlib.util.spec_from_file_location("loop_marker_set_under_test", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ownership


_MISSING = object()


@pytest.mark.parametrize(
    "owner,caller,want",
    [
        (_MISSING, ME, "unsure"), ("", ME, "unsure"), ("  \t", ME, "unsure"), (7, ME, "unsure"),
        ([ME], ME, "unsure"), (None, ME, "unsure"),
        (ME, None, "unsure"), (ME, "", "unsure"), (ME, "   ", "unsure"), (ME, 7, "unsure"), (ME, [ME], "unsure"),
        (7, 7, "unsure"), (_MISSING, None, "unsure"),
        (ME, ME, "mine"), (f"  {ME}\n", ME, "mine"), (ME, f"\t{ME} ", "mine"),
        (THEM, ME, "other"), (ME.upper(), ME, "other"),
    ],
)
def test_ownership_table(owner, caller, want):
    marker = {} if owner is _MISSING else {"owner_session": owner}
    assert _ownership()(marker, caller) == want


@pytest.mark.parametrize("marker", [None, [], "x", 3])
def test_ownership_of_a_non_object_is_unsure(marker):
    assert _ownership()(marker, ME) == "unsure"


def test_importing_the_module_needs_only_the_standard_library_and_has_no_side_effect(tmp_path):
    code = (
        "import sys, os, importlib.util\n"
        "before = (list(sys.path), dict(os.environ))\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(HELPER)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert (list(sys.path), dict(os.environ)) == before\n"
        "assert m.ownership({'owner_session': 'a'}, 'b') == 'other'\n"
    )
    r = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True,
                       timeout=30, cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    assert os.listdir(tmp_path) == []


# --- 2: each verb against mine, unsure and other ------------------------------------------

# (name, owner in the file, caller id)
NOT_OTHER = [("mine", ME, ME), ("mine-after-strip", f" {ME} ", f"{ME}\n"), ("no-owner", None, ME),
             ("no-caller", THEM, None), ("blank-caller", THEM, "  "), ("neither", None, None)]


@pytest.mark.parametrize("name,owner,sid", NOT_OTHER)
def test_set_works_when_not_other(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    _seed(home, owner)
    r = _run(home, "--string", "state", "new", sid=sid)
    _assert_ok(r)
    assert r.stdout == "loop_marker_set: state set\n"
    want = dict(BASE, state="new")
    if owner is not None:
        want["owner_session"] = owner
    assert _data(home) == want
    r = _run(home, "cadence_seconds", "3300", sid=sid)
    assert r.stdout == "loop_marker_set: cadence_seconds set\n"


@pytest.mark.parametrize("args", [("state", '"x"'), ("--string", "state", "x"), ("start",), ("remove",)],
                         ids=["set", "set-string", "start", "remove"])
def test_other_session_is_refused_and_nothing_changes(tmp_path, args):
    home = _home(tmp_path)
    _seed(home, THEM)
    before = _snapshot(home)
    r = _run(home, *args, stdin=START_JSON)
    _assert_refusal(r)
    assert THEM in r.stderr and OLD_STAMP in r.stderr and "claim --reason" in r.stderr, r.stderr
    assert _snapshot(home) == before


@pytest.mark.parametrize("name,owner,sid", NOT_OTHER)
def test_start_replaces_when_not_other(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    _seed(home, owner, claimed={"from": None})
    r = _run(home, "start", sid=sid, stdin=START_JSON)
    _assert_ok(r)
    want = {"kind": "heartbeat", "topic": "t"}
    if sid is not None and sid.strip():
        want["owner_session"] = sid.strip()
    assert _data(home) == want


@pytest.mark.parametrize("name,owner,sid", NOT_OTHER)
def test_start_names_the_owner_it_replaced_when_it_cannot_compare(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    _seed(home, owner)
    os.utime(home / "loop-mode.json", (1_700_000_000, 1_700_000_000))
    r = _run(home, "start", sid=sid, stdin='{"topic": "t"}')
    _assert_ok(r)
    replaced = isinstance(owner, str) and owner.strip() and not (sid and sid.strip())
    want = f"replaced the marker of {owner}, last written 2023-11-14T22:13:20Z"
    assert (want in r.stdout) if replaced else ("replaced" not in r.stdout), r.stdout


@pytest.mark.parametrize("sid", [ME, None])
def test_start_creates_the_marker(tmp_path, sid):
    home = _home(tmp_path)
    r = _run(home, "start", sid=sid, stdin=START_JSON)
    _assert_ok(r)
    assert _data(home).get("owner_session") == sid
    assert ("owner_session" in _data(home)) is (sid is not None)


@pytest.mark.parametrize("sid", [ME, None])
def test_start_drops_owner_and_claim_from_the_input_and_says_so_in_one_line(tmp_path, sid):
    home = _home(tmp_path)
    text = json.dumps({"kind": "work", "owner_session": THEM, "claimed": {"from": "x"}, "topic": "t"})
    r = _run(home, "start", sid=sid, stdin=text)
    _assert_ok(r)
    assert "owner_session" in r.stdout and "claimed" in r.stdout
    want = {"kind": "work", "topic": "t"}
    if sid:
        want["owner_session"] = sid
    assert _data(home) == want


@pytest.mark.parametrize("text", ["", "  \n", "{bad", "[1]", "3", '"x"', '{"a": NaN}', '{"a":1}{"b":2}'])
@pytest.mark.parametrize("seeded", [True, False])
def test_start_refuses_bad_input(tmp_path, text, seeded):
    home = _home(tmp_path)
    if seeded:
        _seed(home, ME)
        before = _snapshot(home)
    r = _run(home, "start", stdin=text)
    _assert_refusal(r)
    # the words by which engram-loop Step 1 tells a wrong input from every other refusal
    assert "start input" in r.stderr or "start needs one JSON object" in r.stderr, r.stderr
    if seeded:
        assert _snapshot(home) == before
    else:
        assert not (home / "loop-mode.json").exists()


def test_start_input_that_is_not_utf8_is_refused_as_start_input(tmp_path):
    home = _home(tmp_path)
    r = subprocess.run([sys.executable, "-I", str(HELPER), "start"], env=_env(home, ME), input=b'{"a": "\xff"}',
                       capture_output=True, timeout=30, cwd=str(home))
    err = r.stderr.decode("utf-8")
    assert r.returncode == 1 and r.stdout == b"", (r.returncode, r.stdout, err)
    assert err.count("\n") == 1 and "cannot read the start input" in err, err
    assert not (home / "loop-mode.json").exists()


@pytest.mark.parametrize("name,owner,sid", [c for c in NOT_OTHER if c[2] and c[2].strip()])
def test_claim_when_not_other(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    _seed(home, owner)
    before = _snapshot(home)
    r = _run(home, "claim", "--reason", "why", sid=sid)
    _assert_ok(r)
    if owner is None:
        assert "claimed from no owner" in r.stdout and OLD_STAMP in r.stdout
        assert _data(home)["owner_session"] == sid and _data(home)["claimed"]["from"] is None
    else:
        assert "already yours" in r.stdout
        assert _snapshot(home) == before


def test_claim_over_another_session(tmp_path):
    home = _home(tmp_path)
    _seed(home, THEM)
    r = _run(home, "claim", "--reason", "after /clear")
    _assert_ok(r)
    assert r.stdout == f"loop_marker_set: claimed from {THEM}; marker last written {OLD_STAMP}\n"
    assert _data(home)["owner_session"] == ME


@pytest.mark.parametrize("sid", [None, "", "  "])
def test_claim_needs_a_known_caller(tmp_path, sid):
    home = _home(tmp_path)
    _seed(home, THEM)
    before = _snapshot(home)
    _assert_refusal(_run(home, "claim", "--reason", "why", sid=sid))
    assert _snapshot(home) == before


@pytest.mark.parametrize(
    "args",
    [("claim",), ("claim", "--reason"), ("claim", "--reason", ""), ("claim", "--reason", "   "),
     ("claim", "--reason", "a\nb"), ("claim", "--reason", "a\x1b[31m"), ("claim", "--reason", "a\rb"),
     ("claim", "--reason", "a\u2028b"), ("claim", "--reason", "x" * 201)],
    ids=["no-option", "no-value", "empty", "blank", "newline", "escape", "cr", "line-separator", "too-long"],
)
def test_claim_refuses_a_bad_reason(tmp_path, args):
    home = _home(tmp_path)
    _seed(home, THEM)
    before = _snapshot(home)
    _assert_refusal(_run(home, *args))
    assert _snapshot(home) == before


def test_claim_takes_a_reason_of_200_characters(tmp_path):
    home = _home(tmp_path)
    _seed(home, THEM)
    _assert_ok(_run(home, "claim", "--reason", "x" * 200))
    assert _data(home)["claimed"]["reason"] == "x" * 200


@pytest.mark.parametrize("name", ["CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION", "SESSION_ID", "CODEX_THREAD_ID"])
def test_no_other_variable_names_the_caller(tmp_path, name):
    home = _home(tmp_path)
    _seed(home, THEM)
    env = dict(_env(home, sid=None), **{name: ME})

    def run(*args, stdin=""):
        return subprocess.run([sys.executable, "-I", str(HELPER), *args], env=env, input=stdin,
                              capture_output=True, text=True, timeout=30, cwd=str(home))

    before = _snapshot(home)
    _assert_refusal(run("claim", "--reason", "why"))
    assert _snapshot(home) == before
    _assert_ok(run("--string", "state", "x"))  # caller unknown: not "other"
    _assert_ok(run("start", stdin=START_JSON))
    assert "owner_session" not in _data(home)


def test_claim_without_a_marker_is_refused_and_creates_none(tmp_path):
    home = _home(tmp_path)
    _assert_refusal(_run(home, "claim", "--reason", "why"))
    assert not (home / "loop-mode.json").exists()


@pytest.mark.parametrize("name,owner,sid", NOT_OTHER)
def test_remove_when_not_other(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    _seed(home, owner)
    r = _run(home, "remove", sid=sid)
    _assert_ok(r)
    assert not (home / "loop-mode.json").exists()
    assert OLD_STAMP in r.stdout
    assert (f"owner {owner.strip()}" if owner else "no owner") in " ".join(r.stdout.split())
    assert "claimed from" not in r.stdout


@pytest.mark.parametrize("sid", [ME, None])
def test_remove_without_a_marker_succeeds(tmp_path, sid):
    home = _home(tmp_path)
    r = _run(home, "remove", sid=sid)
    _assert_ok(r)
    assert "no marker" in r.stdout
    assert not (home / "loop-mode.json").exists()


@pytest.mark.parametrize("name,owner,sid", NOT_OTHER + [("other", THEM, ME)])
def test_show_prints_whose_then_the_file_as_it_is(tmp_path, name, owner, sid):
    home = _home(tmp_path)
    marker = _seed(home, owner)
    before = _snapshot(home)
    r = subprocess.run([sys.executable, "-I", str(HELPER), "show"], env=_env(home, sid),
                       capture_output=True, timeout=30, cwd=str(home))
    assert r.returncode == 0 and r.stderr == b"", r.stderr
    first, rest = r.stdout.split(b"\n", 1)
    assert rest == marker.read_bytes()
    first = first.decode()
    assert first.startswith("loop_marker_set: ") and OLD_STAMP in first
    assert ("claim --reason" in first) is (name == "other")
    words = {"mine": "is yours", "mine-after-strip": "is yours", "no-owner": "has no owner",
             "neither": "has no owner", "no-caller": "cannot tell", "blank-caller": "cannot tell",
             "other": "another session"}
    assert words[name] in first, first
    assert _snapshot(home) == before
    assert not (home / "loop-mode.lockdir").exists(), "show takes no lock"


def test_show_keeps_carriage_returns_and_a_missing_last_newline(tmp_path):
    home = _home(tmp_path)
    (home / "loop-mode.json").write_bytes(b'{"a":\r\n1}')
    r = subprocess.run([sys.executable, "-I", str(HELPER), "show"], env=_env(home),
                       capture_output=True, timeout=30)
    assert r.stdout.split(b"\n", 1)[1] == b'{"a":\r\n1}'


def test_show_without_a_marker_is_exit_1(tmp_path):
    home = _home(tmp_path)
    r = _run(home, "show")
    _assert_refusal(r)
    assert os.listdir(home) == []


@pytest.mark.parametrize("key", ["owner_session", "claimed"])
@pytest.mark.parametrize("flag", [(), ("--string",)])
@pytest.mark.parametrize("sid", [ME, THEM, None])
def test_owner_and_record_are_not_set_by_hand(tmp_path, key, flag, sid):
    home = _home(tmp_path)
    _seed(home, ME)
    before = _snapshot(home)
    r = _run(home, *flag, key, '"x"', sid=sid)
    _assert_refusal(r)
    assert "start and claim" in r.stderr
    assert _snapshot(home) == before


@pytest.mark.parametrize("verb", ["start", "claim", "remove", "show"])
def test_a_key_named_like_a_verb_is_set_with_a_double_dash_or_string(tmp_path, verb):
    home = _home(tmp_path)
    _seed(home, ME)
    _assert_ok(_run(home, "--", verb, "5"))
    assert _data(home)[verb] == 5
    _assert_ok(_run(home, "--string", verb, "six"))
    assert _data(home)[verb] == "six"
    before = _snapshot(home)
    _assert_refusal(_run(home, verb, "7", stdin=START_JSON))
    assert _snapshot(home) == before


def test_reason_belongs_to_claim_only(tmp_path):
    home = _home(tmp_path)
    _seed(home, ME)
    before = _snapshot(home)
    for args in (("remove", "--reason", "x"), ("state", '"y"', "--reason", "x"), ("start", "--reason", "x")):
        _assert_refusal(_run(home, *args, stdin=START_JSON))
    assert _snapshot(home) == before


def test_printed_ids_are_cleaned_and_cut(tmp_path):
    home = _home(tmp_path)
    nasty = "evil\n\x1b[31m\u2028\u202e" + "z" * 200
    for args in (("remove",), ("show",), ("claim", "--reason", "r")):
        _seed(home, nasty)
        r = _run(home, *args)
        line = r.stderr if r.returncode else r.stdout.split("\n", 1)[0] + "\n"
        assert line.count("\n") == 1 and "\x1b" not in line and "\u202e" not in line, repr(line)
        assert "evil??[31m??" in line, repr(line)
        assert "z" * 69 not in line and "z" * 68 in line, repr(line)


def test_marker_option_locks_beside_that_marker(tmp_path):
    home = _home(tmp_path)
    other = _home(tmp_path, "elsewhere")
    path = other / "my-marker.json"
    _assert_ok(_run(home, "--marker", str(path), "start", stdin=START_JSON))
    assert sorted(os.listdir(other)) == ["my-marker.json", "my-marker.lockdir"]
    assert os.listdir(home) == []


@pytest.mark.parametrize("args,code", [(("remove",), 0), (("show",), 1), (("start",), 1),
                                       (("claim", "--reason", "r"), 1), (("state", '"x"'), 1)])
def test_a_missing_data_directory_is_not_created(tmp_path, args, code):
    path = tmp_path / "gone" / "loop-mode.json"
    r = _run(tmp_path, "--marker", str(path), *args, stdin=START_JSON)
    assert r.returncode == code, r.stderr
    assert not (tmp_path / "gone").exists()


# --- 3 / 4: one critical section -------------------------------------------------------------

# Runs the real tool; touches the flag file the first time the lock is found held.
_WAITER = """
import fcntl, runpy, sys
flag, helper = sys.argv[1], sys.argv[2]
real = fcntl.flock
def flock(fd, how):
    try:
        return real(fd, how)
    except BlockingIOError:
        open(flag, "w").close()
        raise
fcntl.flock = flock
sys.argv = [helper] + sys.argv[3:]
runpy.run_path(helper, run_name="__main__")
"""


def _hold(home):
    import fcntl
    lockdir = home / "loop-mode.lockdir"
    lockdir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(lockdir, 0o700)
    fd = os.open(lockdir, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _spawn_waiter(tmp_path, home, flag_name, *args, sid=ME, stdin=""):
    flag = tmp_path / flag_name
    p = subprocess.Popen([sys.executable, "-I", "-c", _WAITER, str(flag), str(HELPER), *args],
                         env=_env(home, sid), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, cwd=str(home))
    p.stdin.write(stdin)
    p.stdin.close()
    p.stdin = None
    return p, flag


def _wait_for(pairs):
    deadline = time.monotonic() + 20
    for p, flag in pairs:
        while not flag.exists():
            assert p.poll() is None, ("ended without ever waiting for the lock", p.communicate())
            assert time.monotonic() < deadline, "never reached the lock"
            time.sleep(0.005)


def _finish(p):
    out, err = p.communicate(timeout=30)
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


@pytest.mark.parametrize("args", [("--string", "state", "A was here"), ("start",), ("remove",)],
                         ids=["set", "start", "remove"])
def test_a_claim_made_while_another_writer_waits_is_not_lost(tmp_path, args):
    home = _home(tmp_path)
    marker = _seed(home, ME)  # A is the owner when it sets out
    fd = _hold(home)
    try:
        a = _spawn_waiter(tmp_path, home, "waiting", *args, stdin=START_JSON)
        _wait_for([a])
        # B claims while it holds the lock (what `claim` writes, written by the lock's holder).
        claimed = dict(BASE, owner_session=THEM, claimed={"from": ME, "to": THEM})
        marker.write_text(json.dumps(claimed), encoding="utf-8")
        after_claim = marker.read_bytes()
    finally:
        os.close(fd)
    r = _finish(a[0])
    _assert_refusal(r)
    assert THEM in r.stderr
    assert marker.read_bytes() == after_claim


def test_a_claim_reads_the_marker_under_the_lock(tmp_path):
    """A waits to claim; the lock's holder changes state and owner; A keeps the new state."""
    home = _home(tmp_path)
    marker = _seed(home, THEM)
    fd = _hold(home)
    try:
        a = _spawn_waiter(tmp_path, home, "waiting", "claim", "--reason", "why")
        _wait_for([a])
        later = dict(BASE, state="written while A waited", owner_session="session-third-0003")
        marker.write_text(json.dumps(later), encoding="utf-8")
    finally:
        os.close(fd)
    _assert_ok(_finish(a[0]))
    data = _data(home)
    assert data["state"] == "written while A waited"
    assert data["owner_session"] == ME and data["claimed"]["from"] == "session-third-0003"


def test_two_starts_in_a_forced_order_have_one_winner(tmp_path):
    home = _home(tmp_path)
    fd = _hold(home)
    try:
        a = _spawn_waiter(tmp_path, home, "a", "start", sid=ME, stdin=START_JSON)
        b = _spawn_waiter(tmp_path, home, "b", "start", sid=THEM, stdin=START_JSON)
        _wait_for([a, b])
        assert not (home / "loop-mode.json").exists()
    finally:
        os.close(fd)
    results = {ME: _finish(a[0]), THEM: _finish(b[0])}
    winners = [sid for sid, r in results.items() if r.returncode == 0]
    assert len(winners) == 1, results
    _assert_refusal(results[THEM if winners == [ME] else ME])
    assert _data(home)["owner_session"] == winners[0]


def test_two_starts_at_once_have_one_winner_every_time(tmp_path):
    for n in range(20):
        home = _home(tmp_path, f"eg{n}")
        ps = []
        for sid in (ME, THEM):
            ps.append(subprocess.Popen(
                [sys.executable, "-I", str(HELPER), "start"], env=_env(home, sid), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        for p in ps:
            p.stdin.write(START_JSON)
            p.stdin.close()
            p.stdin = None
        codes = sorted(_finish(p).returncode for p in ps)
        assert codes == [0, 1], (n, codes)


# --- 5: the lock ---------------------------------------------------------------------------

WRITERS = [("--string", "state", "x"), ("start",), ("claim", "--reason", "r"), ("remove",)]


@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_a_held_lock_is_refused_within_the_bound(tmp_path, args):
    home = _home(tmp_path)
    _seed(home, None)
    before = _snapshot(home)
    fd = _hold(home)
    try:
        t0 = time.monotonic()
        r = _run(home, *args, stdin=START_JSON)
        elapsed = time.monotonic() - t0
    finally:
        os.close(fd)
    _assert_refusal(r)
    assert "lock" in r.stderr
    assert 1.8 <= elapsed < 4, elapsed
    assert _snapshot(home) == before


@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_a_waiter_does_not_go_on_under_a_lock_directory_that_was_replaced(tmp_path, args):
    home = _home(tmp_path)
    _seed(home, None)
    before = _snapshot(home)
    lockdir = home / "loop-mode.lockdir"
    old_fd = _hold(home)
    new_fd = None
    try:
        writer = _spawn_waiter(tmp_path, home, "waiting", *args, stdin=START_JSON)
        _wait_for([writer])
        lockdir.rename(tmp_path / "old.lockdir")
        new_fd = _hold(home)  # a new 0700 directory at the name, locked
        os.close(old_fd)  # the writer can now lock the directory it had opened
        old_fd = None
        r = _finish(writer[0])
    finally:
        for fd in (old_fd, new_fd):
            if fd is not None:
                os.close(fd)
    _assert_refusal(r)
    assert "holds the marker lock" in r.stderr, r.stderr
    assert _snapshot(home) == before


def test_show_does_not_wait_for_the_lock(tmp_path):
    home = _home(tmp_path)
    _seed(home, ME)
    fd = _hold(home)
    try:
        t0 = time.monotonic()
        assert _run(home, "show").returncode == 0
        assert time.monotonic() - t0 < 1.8
    finally:
        os.close(fd)


def test_start_reads_stdin_before_it_takes_the_lock(tmp_path):
    home = _home(tmp_path)
    p = subprocess.Popen([sys.executable, "-I", str(HELPER), "start"], env=_env(home, THEM),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(0.5)
        _assert_ok(_run(home, "start", stdin=START_JSON))  # not held up by the slow writer
    finally:
        p.communicate(START_JSON, timeout=30)


@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_the_lock_directory_is_0700_under_a_loose_umask_and_stays(tmp_path, args):
    home = _home(tmp_path)
    _seed(home, None)
    old = os.umask(0)
    try:
        _assert_ok(_run(home, *args, stdin=START_JSON))
    finally:
        os.umask(old)
    lockdir = home / "loop-mode.lockdir"
    assert lockdir.is_dir() and stat.S_IMODE(lockdir.stat().st_mode) & 0o777 == 0o700
    assert os.listdir(lockdir) == []


def _default_acl(path, spec="g::rwx,o::rwx"):
    if shutil.which("setfacl") is None:
        pytest.skip("setfacl not installed")
    r = subprocess.run(["setfacl", "-d", "-m", spec, str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"filesystem does not support default ACLs: {r.stderr.strip()}")


def test_the_lock_directory_is_closed_to_others_under_a_default_acl(tmp_path):
    home = _home(tmp_path)
    _default_acl(home)
    os.chmod(home, 0o2775)
    _assert_ok(_run(home, "start", stdin=START_JSON))
    _assert_ok(_run(home, "--string", "state", "again"))  # the existing directory is accepted
    assert stat.S_IMODE((home / "loop-mode.lockdir").stat().st_mode) & 0o777 == 0o700


@pytest.mark.parametrize("what", ["link", "file"])
@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_a_wrong_thing_at_the_lock_name_is_refused_not_repaired(tmp_path, what, args):
    home = _home(tmp_path)
    _seed(home, None)
    lockdir = home / "loop-mode.lockdir"
    target = tmp_path / "target"
    if what == "link":
        target.mkdir(mode=0o755)
        os.chmod(target, 0o755)
        lockdir.symlink_to(target)
    else:
        lockdir.write_text("")
        os.chmod(lockdir, 0o644)
    before, lock_before = _snapshot(home), lockdir.lstat()
    r = _run(home, *args, stdin=START_JSON)
    _assert_refusal(r)
    assert "loop-mode.lockdir" in r.stderr
    assert _snapshot(home) == before
    assert lockdir.lstat().st_mode == lock_before.st_mode
    if what == "link":
        assert stat.S_IMODE(target.stat().st_mode) == 0o755, "the link's target is not touched"


@pytest.mark.parametrize("mode", [0o755, 0o710, 0o500], ids=["0755", "0710", "0500"])
@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_our_own_lock_directory_with_another_mode_is_set_to_0700(tmp_path, mode, args):
    home = _home(tmp_path)
    _seed(home, None)
    lockdir = home / "loop-mode.lockdir"
    lockdir.mkdir()
    os.chmod(lockdir, mode)
    _assert_ok(_run(home, *args, stdin=START_JSON))
    assert stat.S_IMODE(lockdir.stat().st_mode) == 0o700


@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_a_recursive_grant_on_the_home_does_not_stop_the_tool(tmp_path, args):
    """The session-start hook's viz grant, as it is: it widens the lock directory's mask."""
    if shutil.which("setfacl") is None or shutil.which("getfacl") is None:
        pytest.skip("setfacl / getfacl not installed")
    home = _home(tmp_path)
    _seed(home, None)
    _assert_ok(_run(home, "--string", "state", "first"))  # the lock directory exists
    other = str(os.getuid() + 1)
    g = subprocess.run(["setfacl", "-R", "-m", f"u:{other}:rX,m::rX", str(home)], capture_output=True, text=True)
    if g.returncode != 0:
        pytest.skip(f"filesystem does not support ACLs: {g.stderr.strip()}")
    lockdir = home / "loop-mode.lockdir"
    assert lockdir.stat().st_mode & 0o070, "precondition: the grant shows as group bits"
    _assert_ok(_run(home, *args, stdin=START_JSON))
    acl = subprocess.run(["getfacl", "-n", "-p", str(lockdir)], capture_output=True, text=True, check=True).stdout
    entry = [ln for ln in acl.splitlines() if ln.startswith(f"user:{other}:")]
    assert len(entry) == 1 and entry[0].split()[1:] == ["#effective:---"], acl


@pytest.mark.parametrize("fake", ["raise PermissionError(1, 'no')", "return None"], ids=["fails", "does-nothing"])
def test_a_lock_directory_that_cannot_be_set_to_0700_is_refused(tmp_path, fake):
    home = _home(tmp_path)
    marker = _seed(home, None)
    lockdir = home / "loop-mode.lockdir"
    lockdir.mkdir()
    os.chmod(lockdir, 0o755)
    code = ("import os, runpy, sys\n"
            "def fchmod(fd, mode):\n"
            f"    {fake}\n"
            "os.fchmod = fchmod\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    before = marker.read_bytes()
    r = subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), "--string", "state", "x"],
                       env=_env(home), capture_output=True, text=True, timeout=30)
    _assert_refusal(r)
    assert "loop-mode.lockdir" in r.stderr and "0o755" in r.stderr, r.stderr
    assert marker.read_bytes() == before


def test_a_foreign_owned_lock_directory_is_refused(tmp_path):
    home = _home(tmp_path)
    marker = _seed(home, None)
    code = ("import os, runpy, sys\n"
            "real = os.geteuid()\n"
            "os.geteuid = lambda: real + 1\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    before = marker.read_bytes()
    r = subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), "--string", "state", "x"],
                       env=_env(home), capture_output=True, text=True, timeout=30)
    _assert_refusal(r)
    assert "owned by uid" in r.stderr
    assert marker.read_bytes() == before


def test_a_flock_that_fails_is_a_refusal(tmp_path):
    home = _home(tmp_path)
    marker = _seed(home, None)
    code = ("import errno, fcntl, runpy, sys\n"
            "def flock(fd, how):\n"
            "    raise OSError(errno.ENOLCK, 'no locks')\n"
            "fcntl.flock = flock\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    before = marker.read_bytes()
    r = subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), "--string", "state", "x"],
                       env=_env(home), capture_output=True, text=True, timeout=30)
    _assert_refusal(r)
    assert marker.read_bytes() == before


def test_a_killed_holder_does_not_block_the_next_call(tmp_path):
    home = _home(tmp_path)
    _seed(home, ME)
    lockdir = home / "loop-mode.lockdir"
    lockdir.mkdir(mode=0o700)
    os.chmod(lockdir, 0o700)
    code = ("import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-I", "-c", code, str(lockdir)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline() == "held\n"
    finally:
        p.kill()
        p.wait(timeout=30)
        p.stdout.close()
    t0 = time.monotonic()
    _assert_ok(_run(home, "--string", "state", "x"))
    assert time.monotonic() - t0 < 1.8


# --- 6: claim changes owner and record only ------------------------------------------------

@pytest.mark.parametrize("owner", [THEM, None, 7])
def test_claim_changes_only_owner_and_record(tmp_path, owner):
    home = _home(tmp_path)
    data = {"kind": "loop", "owner_session": owner, "state": "old", "zeta": [1, {"b": 1, "a": 2}]}
    if owner is None:
        del data["owner_session"]
    _seed(home, raw=json.dumps(data))
    t0 = int(time.time())
    _assert_ok(_run(home, "claim", "--reason", "new session start", sid=f"  {ME}\n"))
    got = _data(home)
    record = got.pop("claimed")
    assert got.pop("owner_session") == ME
    assert got == {k: v for k, v in data.items() if k != "owner_session"}
    want_keys = list(data) + ([] if "owner_session" in data else ["owner_session"]) + ["claimed"]
    assert list(_data(home)) == want_keys
    assert list(record) == ["from", "to", "at", "reason"]
    assert record["from"] == (THEM if owner == THEM else None)
    assert record["to"] == ME and record["reason"] == "new session start"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", record["at"])
    import calendar
    assert t0 <= calendar.timegm(time.strptime(record["at"], "%Y-%m-%dT%H:%M:%SZ")) <= int(time.time())


def test_remove_after_claim_prints_the_first_owner(tmp_path):
    home = _home(tmp_path)
    _seed(home, THEM)
    _assert_ok(_run(home, "claim", "--reason", "sleep"))
    r = _run(home, "remove")
    _assert_ok(r)
    assert f"owner {ME}" in r.stdout and f"claimed from {THEM}" in r.stdout, r.stdout


def test_remove_after_claiming_an_unowned_marker_says_no_owner(tmp_path):
    home = _home(tmp_path)
    _seed(home, None)
    _assert_ok(_run(home, "claim", "--reason", "sleep"))
    assert "claimed from no owner" in _run(home, "remove").stdout


# --- 7: broken JSON, FIFO, directory, symlink ------------------------------------------------

BROKEN = {"bad-json": b"{not json", "not-utf8": b'{"a": "\xff"}', "not-object": b"[1]\n", "deep": b"[" * 100000}


@pytest.mark.parametrize("case", BROKEN)
def test_broken_marker(tmp_path, case):
    home = _home(tmp_path)
    marker = home / "loop-mode.json"
    marker.write_bytes(BROKEN[case])
    before = _snapshot(home)
    changing = (("state", '"x"'), ("claim", "--reason", "r"), ("start",), ("remove",))
    for args in changing:
        _assert_refusal(_run(home, *args, stdin=START_JSON))
        assert _snapshot(home) == before
    r = subprocess.run([sys.executable, "-I", str(HELPER), "show"], env=_env(home), capture_output=True,
                       timeout=30)  # bytes: show passes the file through as it is
    assert r.returncode == 0, r.stderr
    first, rest = r.stdout.split(b"\n", 1)
    assert b"cannot be told" in first and rest == BROKEN[case]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_unreadable_marker(tmp_path):
    home = _home(tmp_path)
    marker = _seed(home, THEM)
    body = marker.read_bytes()
    marker.chmod(0)
    for args in (("state", '"x"'), ("claim", "--reason", "r"), ("show",), ("start",), ("remove",)):
        _assert_refusal(_run(home, *args, stdin=START_JSON))
        assert stat.S_IMODE(marker.lstat().st_mode) == 0
    marker.chmod(0o600)
    assert marker.read_bytes() == body


@pytest.mark.parametrize("what", ["fifo", "directory"])
@pytest.mark.parametrize("args", WRITERS + [("show",)], ids=["set", "start", "claim", "remove", "show"])
def test_a_non_regular_thing_is_refused_by_every_verb_without_a_hang(tmp_path, what, args):
    home = _home(tmp_path)
    marker = home / "loop-mode.json"
    if what == "fifo":
        os.mkfifo(marker)
    else:
        marker.mkdir()
    mode = marker.lstat().st_mode
    r = _run(home, *args, stdin=START_JSON, timeout=15)
    _assert_refusal(r)
    assert "not a readable regular file" in r.stderr
    assert marker.lstat().st_mode == mode


def _link_to(tmp_path, home, owner):
    target = tmp_path / "target.json"
    target.write_text(json.dumps(dict(BASE, owner_session=owner)), encoding="utf-8")
    (home / "loop-mode.json").symlink_to(target)
    return target


@pytest.mark.parametrize("args", WRITERS, ids=["set", "start", "claim", "remove"])
def test_a_symlink_is_refused_by_every_changing_verb(tmp_path, args):
    # Removed-test: tests/test_loop_marker_owner_5368.py::test_a_symlink_is_replaced_or_removed_and_the_target_is_untouched -- renamed to test_a_symlink_is_refused_by_every_changing_verb: a link is refused, not replaced or removed (#5431)
    home = _home(tmp_path)
    target = _link_to(tmp_path, home, None)
    before = target.read_bytes()
    _assert_refusal(_run(home, *args, stdin=START_JSON))
    assert target.read_bytes() == before
    assert (home / "loop-mode.json").is_symlink()


@pytest.mark.parametrize("args", [("state", '"x"'), ("start",), ("remove",)], ids=["set", "start", "remove"])
def test_a_symlink_to_another_sessions_marker_is_refused(tmp_path, args):
    home = _home(tmp_path)
    target = _link_to(tmp_path, home, THEM)
    before = target.read_bytes()
    r = _run(home, *args, stdin=START_JSON)
    _assert_refusal(r)
    assert THEM not in r.stderr and "another session" not in r.stderr, "the target is never read"
    assert (home / "loop-mode.json").is_symlink() and target.read_bytes() == before


@pytest.mark.parametrize("where", ["dangling", "fifo", "directory"])
def test_remove_refuses_a_link_whatever_it_points_at(tmp_path, where):
    # Removed-test: tests/test_loop_marker_owner_5368.py::test_remove_takes_away_a_link_whatever_it_points_at -- renamed to test_remove_refuses_a_link_whatever_it_points_at: remove refuses a link (#5431)
    home = _home(tmp_path)
    target = tmp_path / "t"
    if where == "fifo":
        os.mkfifo(target)
    elif where == "directory":
        target.mkdir()
    (home / "loop-mode.json").symlink_to(target)
    _assert_refusal(_run(home, "remove", timeout=15))
    assert (home / "loop-mode.json").is_symlink()
    assert os.path.lexists(target) is (where != "dangling")


def test_start_refuses_a_dangling_link_without_creating_its_target(tmp_path):
    # Removed-test: tests/test_loop_marker_owner_5368.py::test_start_replaces_a_dangling_link_without_creating_its_target -- renamed to test_start_refuses_a_dangling_link_without_creating_its_target: start refuses a link (#5431)
    home = _home(tmp_path)
    (home / "loop-mode.json").symlink_to(tmp_path / "nowhere")
    _assert_refusal(_run(home, "start", stdin=START_JSON))
    assert (home / "loop-mode.json").is_symlink()
    assert not (tmp_path / "nowhere").exists()


# --- 8: no shipped block writes or removes the marker by hand ---------------------------------

_REMOVE = re.compile(r"(?<![\w-])(rm|unlink|shred|truncate|mv)\s+([^\n;&|`]*)")
# A whole shell word, quoted and bare parts together: "$HOME"/loop-mode.json is ONE target.
_WORD = r"""((?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s;&|"'`])+)"""
_INTO = (re.compile(r"(?<![0-9&<>-])>>?\|?(?![&=])\s*" + _WORD),
         re.compile(r"(?<![\w-])tee\s+(?:-\w+\s+)*" + _WORD))
_PY_WRITE = re.compile(r"os\.(?:remove|unlink)\(|\.unlink\(|\.write_text\(|\.write_bytes\(|open\([^)\n]*['\"][wa]")


def hand_write_verbs(body):
    """What a block does to the marker by hand: redirect into it, or take it away."""
    if "loop-mode.json" not in body:
        return []
    joined = re.sub(r"\\\n[ \t]*", " ", body)
    joined = "\n".join(ln for ln in joined.split("\n") if not ln.lstrip().startswith("#"))
    names = scan._marker_vars(joined)

    def is_marker(token):
        return "loop-mode.json" in token or any(scan._refs(n).search(token) for n in names)

    verbs = set(scan._replace_verbs(body))
    for regex in _INTO:
        if any(is_marker(m.group(1)) for m in regex.finditer(joined)):
            verbs.add("redirect into the marker")
    for m in _REMOVE.finditer(joined):
        if is_marker(m.group(2)):
            verbs.add(m.group(1) + " of the marker")
    for line in joined.split("\n"):
        if _PY_WRITE.search(line) and is_marker(line):
            verbs.add("python write or remove of the marker")
    return sorted(verbs)


def hand_written_blocks(text):
    return [(ln, v, body) for ln, body in scan._blocks(text) for v in [hand_write_verbs(body)] if v]


def _files():
    """The scanner's files; a shell script is one block (its variables live across lines)."""
    return [(rel, f"```\n{text}\n```\n" if rel.endswith(".sh") else text) for rel, text in scan._scan_files()]


_LOOP = "src/engram/skills/claude/engram-loop/SKILL.md"
_SCHOOL = "src/engram/skills/claude/engram-school-day/SKILL.md"
ALLOW = {
    _LOOP: [
        ("then write a new marker with",
         "Step 0: the tool refuses start on a marker it cannot read as an object, so its owner removes it first",
         ("rm of the marker",)),
        ('mv "$pending" "$marker"',
         "the Codex arming script: Codex sessions have no session id here and their block stays as it is",
         ("jq output onto the marker", "mv of the marker", "mv onto the marker", "redirect into the marker",
          "rm of the marker")),
        ('thread_dropin="$HOME/.config/systemd/user/$wake_unit.d/thread.conf"',
         "the Codex end-and-restore block, part of the same Codex transaction",
         ("rm of the marker",)),
        ("If it still refuses, run `show`",
         "the loop's end when the tool refuses for another reason than the owner: the marker must not stay",
         ("rm of the marker",)),
    ],
    _SCHOOL: [
        ("If it still refuses, run `show`",
         "school-day's end, the same case as engram-loop Step 3",
         ("rm of the marker",)),
    ],
    "deploy/autostart/macos/clio-wake-launch.sh": [
        ('mv "$LOOP_MARKER" "$stale_path"',
         "the Mac launcher moves a leftover marker aside only when no claude process lives",
         ("mv of the marker", "mv onto the marker")),
    ],
    "src/engram/skills/claude/engram-sleep/SKILL.md": [
        ('rm -f "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json',
         "sleep's fallback when remove fails for any reason: sleep must never leave the marker behind",
         ("rm of the marker",)),
    ],
}


def test_no_shipped_block_writes_or_removes_the_marker_by_hand(monkeypatch):
    monkeypatch.setattr(scan, "flagged_blocks", hand_written_blocks)
    unallowed, unmatched = scan.audit(_files(), ALLOW)
    assert not unallowed, "use tools/loop_marker_set.py start / remove:\n  " + "\n  ".join(unallowed)
    assert not unmatched, "stale or too-broad ALLOW entries:\n  " + "\n  ".join(unmatched)
    assert all(reason.strip() for entries in ALLOW.values() for _s, reason, _v in entries)


@pytest.mark.parametrize(
    "body",
    [
        'rm -f "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json',
        'cat > "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json <<JSON\n{}\nJSON',
        "printf '%s\\n' '{}' > \"${ENGRAM_HOME:-$HOME/.engram}\"/loop-mode.json",
        'echo x >> "$ENGRAM_HOME/loop-mode.json"',
        'M="$ENGRAM_HOME/loop-mode.json"\nrm "$M"',
        'M="$ENGRAM_HOME/loop-mode.json"\necho x | tee "$M"',
        'unlink "$ENGRAM_HOME/loop-mode.json"',
        "treat the loop as ended — `rm \"$E\"/loop-mode.json` and stop",
        'python3 -c "import os;os.remove(\'$H/loop-mode.json\')"',
    ],
)
def test_the_guard_flags_hand_writes_and_removals(body):
    assert hand_write_verbs(body), body


@pytest.mark.parametrize(
    "body",
    [
        'cat "$ENGRAM_HOME/loop-mode.json" | jq -r .state',
        'python3 tools/loop_marker_set.py start <<JSON\n{"a": "<loop-wake> read loop-mode.json"}\nJSON',
        'python3 tools/loop_marker_set.py remove   # loop-mode.json',
        'rm -f /tmp/other\ncat "$E/loop-mode.json"',
    ],
)
def test_the_guard_passes_reads_and_the_tool(body):
    assert hand_write_verbs(body) == [], body


def _text(rel):
    return (REPO / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["default", "quiet"])
def test_boot_charges_start_and_claim_through_the_tool(name):
    text = _text(f"deploy/autostart/boot-charge-{name}-claude.md")
    step1 = text[text.index("Step 1 — the MARKER FILE"):text.index("Step 2 — ARM")]
    tool = "python3 $HOME/.engram/marketplace/plugins/engram/tools/loop_marker_set.py"
    assert f"`{tool} start`" in step1
    assert f'`{tool} claim --reason "new session start"`' in step1
    assert "another session owns" in step1
    assert f'`{tool} claim --reason "new session start"` and then `start` again.' in step1
    assert "write ~/.engram/loop-mode.json per" not in step1
    assert "\n" not in step1, "the sentences stay inside the charge's one long line"


@pytest.mark.parametrize("name", ["default", "quiet"])
def test_boot_charges_say_what_to_do_when_the_plugin_is_older_than_start(tmp_path, name):
    """A charge can be newer than the installed tool, which then reads `start` as a KEY without a value."""
    text = _text(f"deploy/autostart/boot-charge-{name}-claude.md")
    step1 = text[text.index("Step 1 — the MARKER FILE"):text.index("Step 2 — ARM")]
    answer = "expected KEY and a value"
    assert (f"again. If the answer is `{answer}`, your plugin is older than `start`: create the file as Step 1 of "
            "the installed engram-loop skill says, by hand if it says so.") in step1
    # The same answer to a word that this tool does not know as a verb.
    r = _run(_home(tmp_path), "no-such-verb")
    _assert_refusal(r)
    assert answer in r.stderr
    assert "\n## Step 1 — " in (SKILLS / "engram-loop" / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("skill,needles", [
    ("engram-loop", ['loop_marker_set.py" show', 'loop_marker_set.py" start', 'loop_marker_set.py" claim --reason',
                     'loop_marker_set.py" remove']),
    ("engram-school-day", ['loop_marker_set.py" show', 'loop_marker_set.py" start', 'loop_marker_set.py" remove']),
    ("engram-collaborating-loop", ['loop_marker_set.py" start', 'loop_marker_set.py" remove']),
    ("engram-sleep", ['loop_marker_set.py" claim --reason sleep', 'loop_marker_set.py" remove',
                      "cannot cancel"]),
])
def test_skills_name_the_verbs(skill, needles):
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    for needle in needles:
        assert needle in text, needle


# --- 9: the shipped blocks run as printed -----------------------------------------------------

def _block(skill, must):
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    hits = [textwrap.dedent(m.group("body")) for m in scan._FENCE.finditer(text)
            if m.group("lang") == "bash" and must in m.group("body")]
    assert len(hits) == 1, (skill, must, len(hits))
    return hits[0]


def _recipe_env(tmp_path, sid):
    home = tmp_path / "my home" / "eg"
    home.mkdir(parents=True)
    user = tmp_path / "user"
    venv_py = user / ".engram" / "venv" / "bin" / "python3"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    venv_py.chmod(0o755)
    env = _env(home, sid)
    env.update(HOME=str(user), CLAUDE_PLUGIN_ROOT=str(SRC))
    return home, env


def _bash(script, env, cwd):
    return subprocess.run(["bash", "-c", script], env=env, cwd=str(cwd), capture_output=True,
                          text=True, timeout=60)


@pytest.mark.parametrize("sid", [ME, None], ids=["with-id", "without-id"])
@pytest.mark.parametrize("skill", ["engram-loop", "engram-school-day"])
def test_the_setup_block_runs_as_printed(tmp_path, skill, sid):
    home, env = _recipe_env(tmp_path, sid)
    body = _block(skill, 'loop_marker_set.py" start')
    r = _bash("set -e\n" + body, env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "loop_marker_set: marker written" in r.stdout
    data = _data(home)
    assert data.get("owner_session") == sid and ("owner_session" in data) is (sid is not None)
    assert type(data["cadence_seconds"]) is int and data["pacer"] == "scheduleWakeup"
    assert list(data)[0] == "FIRST_ACTION" and re.match(r"\d{4}-", data["activated"])


@pytest.mark.parametrize("sid", [ME, None], ids=["with-id", "without-id"])
def test_the_school_day_check_recognises_what_its_setup_wrote(tmp_path, sid):
    home, env = _recipe_env(tmp_path, sid)
    assert _bash(_block("engram-school-day", 'loop_marker_set.py" start'), env, tmp_path).returncode == 0
    check = _block("engram-school-day", "OK live school-day")
    r = _bash(check, env, tmp_path)
    assert "OK live school-day" in r.stdout and "Wrong-loop" not in r.stdout, r.stdout
    (home / "loop-mode.json").write_text('{"skill": "other"}')
    assert "Wrong-loop" in _bash(check, env, tmp_path).stdout


def test_the_school_day_check_does_not_pass_another_sessions_marker(tmp_path):
    home, env = _recipe_env(tmp_path, ME)
    check = _block("engram-school-day", "OK live school-day")
    _seed(home, THEM, skill="school-day")
    out = _bash(check, env, tmp_path).stdout
    assert "OK live school-day" not in out and "Another session's marker" in out, out
    # a loop of another kind is not this skill's to claim
    _seed(home, THEM, skill="something-else")
    out = _bash(check, env, tmp_path).stdout
    assert "do not claim" in out and "Step 0" not in out and "OK live" not in out, out
    # only the first line speaks of the owner: the same words inside the marker do not
    _seed(home, ME, skill="school-day", state="the marker belongs to another session")
    out = _bash(check, env, tmp_path).stdout
    assert "OK live school-day" in out and "Another session" not in out, out


@pytest.mark.parametrize("case", ["refused", "no-marker"])
def test_the_school_day_check_does_not_call_a_refused_show_a_wrong_loop(tmp_path, case):
    home, env = _recipe_env(tmp_path, ME)
    if case == "refused":
        (home / "loop-mode.json").mkdir()
    r = _bash(_block("engram-school-day", "OK live school-day"), env, tmp_path)
    assert r.stdout == "show refused — decide by engram-loop Step 0\n", (r.stdout, r.stderr)
    assert r.stderr.startswith("loop_marker_set: "), r.stderr


@pytest.mark.parametrize("sid", [ME, None], ids=["with-id", "without-id"])
@pytest.mark.parametrize("owner", [THEM, ME, None], ids=["theirs", "mine", "unowned"])
def test_sleeps_block_removes_the_marker_whoever_owns_it(tmp_path, owner, sid):
    home, env = _recipe_env(tmp_path, sid)
    _seed(home, owner)
    r = _bash(_block("engram-sleep", 'loop_marker_set.py" claim'), env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not (home / "loop-mode.json").exists()
    if owner == THEM:
        line = f"claimed from {THEM}; marker last written {OLD_STAMP}" if sid else f"owner {THEM}, last written {OLD_STAMP}"
        assert line in r.stdout, r.stdout


@pytest.mark.parametrize("sid", [ME, None], ids=["with-id", "without-id"])
@pytest.mark.parametrize("case", ["lock-held", "theirs-with-nan", "tool-missing"])
def test_sleeps_block_removes_the_marker_when_the_tool_refuses(tmp_path, case, sid):
    home, env = _recipe_env(tmp_path, sid)
    fd = None
    if case == "theirs-with-nan":
        _seed(home, raw='{"owner_session": "%s", "x": NaN}' % THEM)
    else:
        _seed(home, THEM)
    if case == "lock-held":
        fd = _hold(home)
    if case == "tool-missing":
        env["CLAUDE_PLUGIN_ROOT"] = str(tmp_path / "no-plugin")
    try:
        r = _bash(_block("engram-sleep", 'loop_marker_set.py" claim'), env, tmp_path)
    finally:
        if fd is not None:
            os.close(fd)
    assert r.returncode == 0, r.stderr
    assert not (home / "loop-mode.json").exists(), r.stderr
    if case == "lock-held":
        assert "holds the marker lock" in r.stderr, r.stderr
        assert THEM in r.stdout, "sleep must be able to name whose marker it removed"
    elif case == "theirs-with-nan" and sid:
        assert f"belongs to another session ({THEM})" in r.stderr, r.stderr


def test_sleep_reports_a_refused_remove():
    text = (SKILLS / "engram-sleep" / "SKILL.md").read_text(encoding="utf-8")
    step = text[text.index("3. **Remove the marker**"):text.index("**Result:** the next session starts")]
    assert "for any reason" in step and "the refusal line" in step
    assert "today's history file" in step and "final line" in step
    assert ("the marker was another session's. Name that id and time in today's history file (Step 4) and on "
            "sleep's final line (Step 9.75).") in step
    assert ("If the first line of `show` names another session, name that session there too, and say that sleep "
            "cannot cancel its armed wakes.") in step


def test_sleeps_first_command_does_not_break_the_pipe(tmp_path):
    """`head` may exit while `show` still writes, and then `show` prints a traceback."""
    home, env = _recipe_env(tmp_path, ME)
    _seed(home, THEM, state="x" * 200_000)  # more than a pipe holds, so an early exit always shows
    r = _bash(_block("engram-sleep", 'loop_marker_set.py" claim'), env, tmp_path)
    assert r.returncode == 0 and r.stderr == "", r.stderr[-600:]
    assert THEM in r.stdout.splitlines()[0]


def test_step_0_decides_each_first_line():
    text = (SKILLS / "engram-loop" / "SKILL.md").read_text(encoding="utf-8")
    step = text[text.index("## Step 0"):text.index("**Presence gate")]
    flat = " ".join(step.split())
    # Each condition is held together with its action, so that neither can change alone.
    for sentence in (
        # one piece, up to the command: no sentence can be put between the cases and the claim
        "- Written about one cadence ago or longer: claim it, then go on as for your own. "
        "- Written clearly more recently: another session is running the loop. So do not claim, "
        "do not run the loop body, and do not re-arm. Say so. "
        "- No `<loop-wake>` prompt: claim it only if you know that loop is the one you continue. "
        "If not, do not run the loop body and do not re-arm. Say so. "
        '```bash "$HOME/.engram/venv/bin/python3"',
        "- **cannot tell** (the first line says this session's id is unknown) → go on as for your own marker.",
        "- **cannot be told (not a JSON object)** → the loop's state is lost. Do not run the loop body from this "
        "marker. Say so.",
        # condition and action in one piece: the removal by hand is for a loop known to be one's own
        "Only when you know the loop is yours and it should go on: remove the file by hand first "
        '(`rm "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json`), then write a new marker with `start` (Step 1), '
        "taking the state from the history file. If you do not know that the loop is yours: do not remove the file, "
        "do not run the loop, and say so.",
        "- **`show` refuses with anything other than `no marker`** → say the line and run `show` once more. If it "
        "still refuses: do not run the loop body, do not arm a new wake, and leave the file. Only when the line "
        "itself offers `rm` and you know the loop is yours and should go on: do as in the branch above.",
        "count more than 3600 as 3600",
    ):
        assert flat.count(sentence) == 1, sentence
    assert flat.count(
        "it may still be your own loop. `/clear` gives you a new session id, and wakes armed before it still arrive. "
        "- A `<loop-wake>` prompt reached this session: compare the `last written` time in the first line with now, "
        "against the marker's `cadence_seconds` (") == 1
    item = text[text.index("b. **Rewrite the marker's `state`**"):text.index("c. **Arm at")]
    item = " ".join(item.split())
    assert item.count(
        "If the write is refused, the work of this iteration is still done: do not run the loop body again, also "
        "where Step 0 says to go on. Say the line. Unless it names another owner, try the write once more. If the "
        "state is still not written, write it to today's history file and say that the marker does not hold it. "
        "Then run `show`, and once more if it refuses. The answer of the LAST `show` decides: - Yours, no owner, or "
        "it cannot tell because this session's id is unknown: arm as in c. - Another session's: decide by Step 0's "
        "rule. If you claim the marker, write the state into it and arm as in c. If not, arm no wake. - Anything "
        "else (no marker, not a JSON object, `show` still refuses): go by Step 0's branches. If you write a new "
        "marker there, with this state, arm as in c. If not, arm no wake. If a wake is already armed (a "
        "reply-carrying turn arms in the same block as this write) and the rule says to arm none: stop that wake "
        "with `ScheduleWakeup` and `stop: true`, before the reply.") == 1


def test_the_school_day_keeps_its_position_when_the_counter_write_is_refused():
    flat = " ".join((SKILLS / "engram-school-day" / "SKILL.md").read_text(encoding="utf-8").split())
    for sentence in (
        "If the last entry of the scratch log names a later position, a write was refused: take the position from the "
        "log and set it in the marker first.",
        "If the write is refused, go by engram-loop SKILL.md Step 2 item 3b.",
        "Write the next cycle and iteration into the scratch log (Step 4).",
    ):
        assert flat.count(sentence) == 1, sentence


def test_step_1_says_what_to_do_when_start_refuses_what_is_at_the_path():
    text = (SKILLS / "engram-loop" / "SKILL.md").read_text(encoding="utf-8")
    step = " ".join(text[text.index("## Step 1 "):text.index("## Step 1.5")].split())
    assert step.count(
        "If the line is about the JSON you passed (it names `start input`, or says `start needs one JSON object`), "
        "correct the JSON and run `start` again. If `start` refuses for any other reason, say the line and try once "
        "more. If it still refuses, the loop has not started: arm no wake. Only when the line itself offers `rm` and you know that the marker is your loop's: "
        "run that `rm`, then `start` again. Otherwise leave what is there and ask the user.") == 1
    school = (SKILLS / "engram-school-day" / "SKILL.md").read_text(encoding="utf-8")
    assert school.count("(see engram-loop SKILL.md, also for what to do if it refuses)") == 1


@pytest.mark.parametrize("skill", ["engram-loop", "engram-school-day"])
def test_the_loop_end_says_what_to_do_on_a_refusal_that_is_not_about_the_owner(skill):
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if "not about the owner" in ln]
    assert len(lines) == 1, lines
    # The lock is taken before the owner is checked, so a lock refusal does not say whose the marker is.
    assert lines[0].endswith(
        "say the line and try once more. If it still refuses, run `show`. If its first line says the marker belongs "
        "to another session, leave the marker; if it is the loop you ran, say that its marker stays behind. If `show` "
        "fails too, leave the marker and say so; only when its line offers `rm` and you know that the marker is your "
        "loop's, run that `rm`. If its first line says that the owner cannot be told and you do not "
        "know that the marker is your loop's, leave it and say so. Otherwise run "
        '`rm -f "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json`.')


def test_the_loop_end_leaves_another_sessions_loop():
    text = " ".join((SKILLS / "engram-loop" / "SKILL.md").read_text(encoding="utf-8").split())
    assert text.count("It refuses another session's marker: that loop is not yours, so leave it.") == 1


def test_school_day_sends_another_sessions_marker_to_step_0():
    text = (SKILLS / "engram-school-day" / "SKILL.md").read_text(encoding="utf-8")
    assert text.count("present → live, another session's → run the check below before you claim)") == 1
    assert text.count("Another session's marker — decide by engram-loop Step 0") == 1


def test_show_names_the_owner_while_the_lock_is_held(tmp_path):
    """What the loop-end sentence rests on."""
    home = _home(tmp_path)
    _seed(home, THEM)
    fd = _hold(home)
    try:
        r = _run(home, "show")
    finally:
        os.close(fd)
    assert r.returncode == 0 and THEM in r.stdout.splitlines()[0]
    assert "belongs to another session" in r.stdout.splitlines()[0]


@pytest.mark.parametrize("skill", ["engram-loop", "engram-school-day"])
def test_the_end_block_runs_as_printed(tmp_path, skill):
    home, env = _recipe_env(tmp_path, ME)
    _seed(home, ME)
    r = _bash(_block(skill, 'loop_marker_set.py" remove'), env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not (home / "loop-mode.json").exists()


# --- 10 [engram 5431]: what is at the marker path, against every verb -----------------------------

VERB_ARGS = {"set": ("--string", "state", "x"), "claim": ("claim", "--reason", "r"), "start": ("start",),
             "remove": ("remove",), "show": ("show",)}
CHANGING = ["set", "claim", "start", "remove"]
_ROOT_SKIP = pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
# rows by what the tool knows about the marker
NOT_ONE_FILE = ["link-mine", "link-theirs", "link-dangling", "link-fifo", "link-directory", "hard-link", "fifo",
                "directory", "socket", "closed-fifo", "closed-directory", "closed-hard-link"]
NO_OWNER_TOLD = ["mode-000", "bad-json", "not-utf8", "not-object", "deep"]


def _rows(names):
    return [pytest.param(n, marks=_ROOT_SKIP) if n == "mode-000" or n.startswith("closed-") else n for n in names]


def _build(tmp_path, home, row):
    """Put ``row`` at the marker path; a target, where there is one, is ``tmp_path/target``."""
    marker, target = home / "loop-mode.json", tmp_path / "target"
    good = lambda owner: json.dumps(dict(BASE, owner_session=owner)).encode()
    if row == "absent":
        return
    if row.startswith("closed-"):  # mode 000: still named as what it is, not as a file nobody can read
        _build(tmp_path, home, row[len("closed-"):])
        os.chmod(marker, 0)
        return
    if row in ("link-mine", "link-theirs", "hard-link"):
        target.write_bytes(good(THEM if row == "link-theirs" else ME))
        os.chmod(target, 0o600)
        if row == "hard-link":
            os.link(target, marker)
        else:
            marker.symlink_to(target)
    elif row.startswith("link-"):
        if row == "link-fifo":
            os.mkfifo(target)
        elif row == "link-directory":
            target.mkdir()
        marker.symlink_to(target)
    elif row == "fifo":
        os.mkfifo(marker)
    elif row == "directory":
        marker.mkdir()
    elif row == "socket":
        import socket
        with socket.socket(socket.AF_UNIX) as sock:
            here = os.getcwd()
            os.chdir(home)  # a socket address has a short length limit
            try:
                sock.bind("loop-mode.json")
            finally:
                os.chdir(here)
    else:
        marker.write_bytes(good(ME) if row in ("mode-000", "ok") else BROKEN[row])
        os.chmod(marker, 0 if row == "mode-000" else 0o640)


def _state_of(path):
    """Inode, kind and mode, mtime, link text and bytes of ``path``; None when nothing is there."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    link = os.readlink(path) if stat.S_ISLNK(st.st_mode) else None
    body = None
    if stat.S_ISREG(st.st_mode):
        mode = stat.S_IMODE(st.st_mode)
        os.chmod(path, mode | 0o400)
        body = Path(path).read_bytes()
        os.chmod(path, mode)
    return st.st_ino, st.st_mode, st.st_mtime_ns, link, body


def _world(tmp_path, home):
    names = sorted(n for n in os.listdir(home) if n != "loop-mode.lockdir")
    return names, _state_of(home / "loop-mode.json"), _state_of(tmp_path / "target")


def _words(tmp_path, r):
    """The refusal without the paths, whose names hold the test's own words."""
    return r.stderr.replace(str(tmp_path), "<T>")


@pytest.mark.parametrize("verb", list(VERB_ARGS))
@pytest.mark.parametrize("row", _rows(NOT_ONE_FILE))
def test_what_is_not_one_regular_file_is_refused_unread(tmp_path, row, verb):
    home = _home(tmp_path)
    _build(tmp_path, home, row)
    before = _world(tmp_path, home)
    r = _run(home, *VERB_ARGS[verb], stdin=START_JSON, timeout=15)
    _assert_refusal(r)
    assert _world(tmp_path, home) == before
    said = _words(tmp_path, r)
    assert ("not a single regular file" if row.endswith("hard-link") else "not a regular file") in said, said
    assert "nothing was read or changed" in said, said
    for word in (ME, THEM, "another session", "whose", "claim", "start", "remove", "rm "):
        assert word not in said, (word, said)
    if row == "closed-directory":
        marker = home / "loop-mode.json"
        os.chmod(marker, 0o700)  # so that the temporary tree can be cleared


@pytest.mark.parametrize("verb", list(VERB_ARGS))
@pytest.mark.parametrize("row", _rows(NO_OWNER_TOLD))
def test_a_file_whose_owner_cannot_be_told(tmp_path, row, verb):
    home = _home(tmp_path)
    _build(tmp_path, home, row)
    marker = home / "loop-mode.json"
    before = _world(tmp_path, home)
    if verb == "show" and row != "mode-000":  # bytes: show passes the file through as it is
        r = subprocess.run([sys.executable, "-I", str(HELPER), "show"], env=_env(home), capture_output=True,
                           timeout=30)
        assert r.returncode == 0 and r.stderr == b"", r.stderr
        first, rest = r.stdout.split(b"\n", 1)
        assert b"whose this marker is cannot be told" in first and rest == BROKEN[row]
        assert _world(tmp_path, home) == before
        return
    r = _run(home, *VERB_ARGS[verb], stdin=START_JSON, timeout=15)
    _assert_refusal(r)
    assert _world(tmp_path, home) == before
    said = _words(tmp_path, r)
    assert "cannot tell whose marker it is" in said and "if this loop is yours" in said, said
    assert "nothing was read or changed" not in said and "claim" not in said, said
    assert ("run start again" in said) is (verb != "remove"), said
    if verb == "remove":
        assert "run start" not in said, said  # a decoder's own words may hold "start"
    # the way out, as printed, then the command it names: neither is refused
    command = re.search(r"\((rm [^)]*)\)", r.stderr).group(1)
    assert subprocess.run(["bash", "-c", command], timeout=30).returncode == 0
    assert not os.path.lexists(marker)
    _assert_ok(_run(home, *VERB_ARGS["remove" if verb == "remove" else "start"], stdin=START_JSON))


@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_the_table_row_for_no_marker(tmp_path, verb):
    home = _home(tmp_path)
    r = _run(home, *VERB_ARGS[verb], stdin=START_JSON)
    if verb == "start":
        _assert_ok(r)
        assert _data(home)["owner_session"] == ME
        return
    if verb == "remove":
        _assert_ok(r)
        assert "nothing to remove" in r.stdout
    else:
        _assert_refusal(r)
        assert ("no marker" if verb == "show" else "marker file not found") in r.stderr
    assert not os.path.lexists(home / "loop-mode.json")


@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_the_table_row_for_a_json_object(tmp_path, verb):
    home = _home(tmp_path)
    _build(tmp_path, home, "ok")
    r = _run(home, *VERB_ARGS[verb], stdin=START_JSON)
    assert r.returncode == 0 and r.stderr == "", r.stderr


@pytest.mark.parametrize("verb", CHANGING)
def test_the_link_of_issue_5431_is_not_copied_into_a_readable_file(tmp_path, verb):
    home = _home(tmp_path)
    _build(tmp_path, home, "link-mine")
    before = _world(tmp_path, home)
    old = os.umask(0o022)
    try:
        _assert_refusal(_run(home, *VERB_ARGS[verb], stdin=START_JSON))
    finally:
        os.umask(old)
    assert _world(tmp_path, home) == before
    assert stat.S_IMODE((tmp_path / "target").stat().st_mode) == 0o600


@pytest.mark.parametrize("swap", ["link", "fifo"])
@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_a_swap_after_the_look_is_still_not_followed(tmp_path, verb, swap):
    """The path is a regular file when looked at and something else when opened."""
    home = _home(tmp_path)
    _build(tmp_path, home, "ok")
    marker, target = home / "loop-mode.json", tmp_path / "target"
    target.write_bytes(marker.read_bytes())
    target_before = _state_of(target)
    put = f"os.symlink({str(target)!r}, m)" if swap == "link" else "os.mkfifo(m)"
    code = ("import os, runpy, sys\n"
            f"m = {str(marker)!r}\n"
            "real = os.lstat\n"
            "def lstat(p, *a, **k):\n"
            "    st = real(p, *a, **k)\n"
            "    if os.fspath(p) == m:\n"
            "        os.lstat = real\n"
            "        os.unlink(m)\n"
            f"        {put}\n"
            "    return st\n"
            "os.lstat = lstat\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), *VERB_ARGS[verb]], env=_env(home),
                       input=START_JSON, capture_output=True, text=True, timeout=15, cwd=str(home))
    _assert_refusal(r)
    assert "nothing was read or changed" in r.stderr, r.stderr
    assert (marker.is_symlink() if swap == "link" else stat.S_ISFIFO(marker.lstat().st_mode))
    assert _state_of(target) == target_before


def _run_with(home, before, verb):
    """One tool call with the lines ``before`` run first in its process."""
    code = ("import json, os, runpy, sys\n"
            f"sys.path.insert(0, {str(SRC)!r})\n"
            f"m = {str(home / 'loop-mode.json')!r}\n" + before +
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    return subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), *VERB_ARGS[verb]], env=_env(home),
                          input=START_JSON, capture_output=True, text=True, timeout=15, cwd=str(home))


def _after_the_look(do):
    """Lines that run ``do`` once, right after the first ``os.lstat`` of the marker."""
    return ("real = os.lstat\n"
            "def lstat(p, *a, **k):\n"
            "    st = real(p, *a, **k)\n"
            "    if os.fspath(p) == m:\n"
            "        os.lstat = real\n"
            f"        {do}\n"
            "    return st\n"
            "os.lstat = lstat\n")


@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_a_marker_removed_after_the_look_is_absent(tmp_path, verb):
    home = _home(tmp_path)
    marker = _seed(home, owner=ME)
    r = _run_with(home, _after_the_look("os.unlink(m)"), verb)
    if verb == "start":
        _assert_ok(r)
        assert _data(home)["owner_session"] == ME
        return
    if verb == "remove":
        _assert_ok(r)
        assert "nothing to remove" in r.stdout
    else:
        _assert_refusal(r)
        assert ("no marker" if verb == "show" else "marker file not found") in r.stderr, r.stderr
    assert not marker.exists()


def _failing(call):
    """Lines that make ``os.<call>`` of the marker fail with an OSError, whoever runs the test."""
    return (f"real = os.{call}\n"
            "def fail(p, *a, **k):\n"
            "    if os.fspath(p) == m:\n"
            "        raise PermissionError(13, 'injected')\n"
            "    return real(p, *a, **k)\n"
            f"os.{call} = fail\n")


def test_a_remove_that_cannot_unlink_says_so_and_leaves_the_marker(tmp_path):
    home = _home(tmp_path)
    _seed(home, owner=ME)
    before = _snapshot(home)
    r = _run_with(home, _failing("unlink"), "remove")
    _assert_refusal(r)
    assert "could not remove" in r.stderr and "injected" in r.stderr, r.stderr
    assert "marker removed" not in r.stdout
    assert _snapshot(home) == before


@pytest.mark.parametrize("verb", ["show", "set"])
def test_a_marker_that_cannot_be_looked_at_is_not_called_absent(tmp_path, verb):
    home = _home(tmp_path)
    _seed(home, owner=ME)
    before = _snapshot(home)
    r = _run_with(home, _failing("lstat"), verb)
    _assert_refusal(r)
    assert "cannot look at the marker" in r.stderr and "injected" in r.stderr, r.stderr
    assert "no marker" not in r.stderr and "not found" not in r.stderr, r.stderr
    assert _snapshot(home) == before


def test_a_path_under_a_regular_file_reads_as_no_marker(tmp_path):
    home = _home(tmp_path)
    parent = home / "plain"
    parent.write_text("a file", encoding="utf-8")
    r = _run(home, "--marker", str(parent / "loop-mode.json"), "show")
    _assert_refusal(r)
    assert r.stderr.startswith("loop_marker_set: no marker: "), r.stderr


def test_show_prints_the_time_of_the_marker_it_prints(tmp_path):
    """Another writer replaces an old marker between the look and the open: owner, state and time are
    those of the new one.  Step 0 decides by that time whether another session's loop still runs."""
    home = _home(tmp_path)
    marker = _seed(home, owner=ME)
    os.utime(marker, (OLD_MTIME, OLD_MTIME))
    fresh = home / "fresh"
    fresh.write_text(json.dumps(dict(BASE, owner_session=THEM)), encoding="utf-8")
    newer = OLD_MTIME + 86400
    os.utime(fresh, (newer, newer))
    r = _run_with(home, _after_the_look(f"os.replace({str(fresh)!r}, m)"), "show")
    assert r.returncode == 0, r.stderr
    first = r.stdout.split("\n", 1)[0]
    assert THEM in first
    assert time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(newer)) in first, first


@pytest.mark.parametrize("verb", ["set", "claim", "start"])
def test_a_link_put_in_place_after_the_read_is_not_written_through(tmp_path, verb):
    """The read refuses a link, so only this order reaches the write with one at the path."""
    home = _home(tmp_path)
    # claim writes nothing for a marker that is already ours
    marker, target = _seed(home, owner=THEM if verb == "claim" else ME), tmp_path / "target"
    target.write_text("another file\n", encoding="utf-8")
    before = _state_of(target)
    r = _run_with(home, "import engram_config_io as io\n"
                        "real = io.atomic_write_text\n"
                        "def write(p, *a, **k):\n"
                        "    assert os.fspath(p) == m\n"
                        "    os.unlink(m)\n"
                        f"    os.symlink({str(target)!r}, m)\n"
                        "    print('planted', file=sys.stderr)\n"
                        "    return real(p, *a, **k)\n"
                        "io.atomic_write_text = write\n", verb)
    assert r.returncode == 0 and r.stderr == "planted\n", r.stderr
    assert _state_of(target) == before
    assert not marker.is_symlink() and _data(home)["owner_session"] == ME


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_offered_rm_works_for_a_home_with_shell_characters(tmp_path):
    home = _home(tmp_path, "a b;c $(d) 'e'")
    marker = home / "loop-mode.json"
    marker.write_bytes(b"{not json")
    bystander = tmp_path / "a"
    bystander.write_text("stays", encoding="utf-8")
    r = _run(home, "remove")
    _assert_refusal(r)
    offered = r.stderr[r.stderr.index("by hand (") + len("by hand ("):].rstrip("\n")
    assert offered.startswith("rm ") and offered.endswith(")"), offered
    done = subprocess.run(["bash", "-c", offered[:-1]], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert not marker.exists() and bystander.exists()


@pytest.mark.parametrize("times", [1, 2, 10**6])
@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_a_marker_replaced_while_it_is_opened_is_looked_at_again(tmp_path, verb, times):
    """Another writer puts a new marker in place between the open and the check: the opened file then
    has no name left (0 hard links).  That is a good marker, not a planted one; `show` takes no lock."""
    home = _home(tmp_path)
    marker = _seed(home, owner=ME)
    code = ("import json, os, runpy, sys\n"
            f"m, left = {str(marker)!r}, [{times}]\n"
            "real = os.open\n"
            "def opened(p, *a, **k):\n"
            "    fd = real(p, *a, **k)\n"
            "    if p == m and left[0]:\n"
            "        left[0] -= 1\n"
            "        data = json.load(open(m)); data['fresh'] = data.get('fresh', 0) + 1\n"
            "        with open(m + '.new', 'w') as f: json.dump(data, f)\n"
            "        os.replace(m + '.new', m)\n"
            "    return fd\n"
            "os.open = opened\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(HELPER), *VERB_ARGS[verb]], env=_env(home),
                       input=START_JSON, capture_output=True, text=True, timeout=15, cwd=str(home))
    if times > 2:
        _assert_refusal(r)
        assert "keeps being replaced" in r.stderr and "nothing was changed; try again" in r.stderr, r.stderr
        assert "regular file" not in r.stderr and "rm " not in r.stderr, r.stderr
        assert _data(home)["owner_session"] == ME
        return
    assert r.returncode == 0 and r.stderr == "", r.stderr
    if verb == "show":
        assert json.loads(r.stdout.split("\n", 1)[1])["fresh"] == times
    elif verb == "remove":
        assert not marker.exists()
    elif verb != "start":
        assert _data(home)["fresh"] == times, "the change is made on the marker that is there now"


@pytest.mark.parametrize("verb", list(VERB_ARGS))
def test_a_link_in_a_parent_directory_still_works(tmp_path, verb):
    real = _home(tmp_path, "real")
    _build(tmp_path, real, "ok")
    home = tmp_path / "via"
    home.symlink_to(real)
    r = _run(home, *VERB_ARGS[verb], stdin=START_JSON)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert home.is_symlink()
    assert (real / "loop-mode.json").exists() is (verb != "remove")


def test_the_strict_byte_read_returns_the_bytes_and_refuses_the_rest(tmp_path):
    sys.path.insert(0, str(SRC))
    try:
        from engram_regular_io import NotRegularFile, read_regular_bytes_strict
    finally:
        sys.path.remove(str(SRC))
    plain = tmp_path / "plain"
    plain.write_bytes(b"a\r\nb\xff")
    body, st = read_regular_bytes_strict(plain)
    assert body == b"a\r\nb\xff"
    assert (st.st_ino, st.st_mtime_ns) == (plain.stat().st_ino, plain.stat().st_mtime_ns)
    (tmp_path / "link").symlink_to(plain)
    os.mkfifo(tmp_path / "fifo")
    for name in ("link", "fifo"):
        with pytest.raises(NotRegularFile):
            read_regular_bytes_strict(tmp_path / name)
    os.link(plain, tmp_path / "second")
    with pytest.raises(NotRegularFile):
        read_regular_bytes_strict(plain)
    with pytest.raises(FileNotFoundError):
        read_regular_bytes_strict(tmp_path / "absent")


@pytest.mark.parametrize("row", _rows([n for n in NOT_ONE_FILE if not n.endswith("directory") or n == "link-directory"]
                                       + NO_OWNER_TOLD))
def test_sleeps_block_clears_every_row_that_rm_can(tmp_path, row):
    home, env = _recipe_env(tmp_path, ME)
    _build(tmp_path, home, row)
    target_before = _state_of(tmp_path / "target")
    r = _bash(_block("engram-sleep", 'loop_marker_set.py" claim'), env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not os.path.lexists(home / "loop-mode.json"), r.stderr
    if not row.endswith("hard-link"):  # removing one of two names changes the other's link count only
        assert _state_of(tmp_path / "target") == target_before


def test_sleep_does_not_promise_a_first_line_from_a_marker_show_cannot_read():
    text = (SKILLS / "engram-sleep" / "SKILL.md").read_text(encoding="utf-8")
    assert text.count("Run `show` first: when it can read the marker, its first line says whose the marker is, "
                      "also when the other two commands are refused.") == 1
