"""The SessionStart state hook (engram 5368, slice 2a): the main mind's transcript record, then cleanup.

Every run of the hook is a real process with a temporary ENGRAM_HOME and HOME. Where a failure or a
small budget has to be forced, a short driver patches the state module in that process and then runs the
hook file. A folder is removed only on the eighth date on which it is found due: `Seat.seed` runs cleanup
on the seven dates before, in this process, so a folder that is due there is 27 days old and not 20.
"""

import ast
import concurrent.futures
import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import engram_state
from engram_state import Mind, StateStore

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "engram"
HOOK_NAME = "engram-state-start-hook.py"
HOOK = SRC / "hooks" / "claude" / HOOK_NAME
TP = "transcript-path"
DAY = 86400
SID = "start-session"
SEEN = "cleanup-seen"
DATES = 7
OLD = 20 + DATES  # days: old enough to be due at the first of the seven dates
_LOST = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "This session had no '
         'saved state of its own, so it starts empty. A hint you already saw may come once more."}}\n')
_NO_TRANSCRIPT = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "No transcript '
                  'was named for this session: its hint memory is kept without a record."}}\n')


def _env(tmp_path, home):
    env = {k: v for k, v in os.environ.items() if k not in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    env["ENGRAM_HOME"] = str(home)
    env["HOME"] = str(tmp_path / "userhome")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class Seat:
    """A temporary ENGRAM_HOME with a folder of transcripts beside it."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home = tmp_path / "data"
        self.home.mkdir()
        (tmp_path / "userhome").mkdir()
        self.transcripts = tmp_path / "transcripts"
        self.transcripts.mkdir()
        self.store = StateStore(self.home)

    def run(self, payload, hook=HOOK, setup=None, extra_env=None, out=""):
        """`payload` is a dict (sent as JSON) or the raw text. `setup` is code that patches
        engram_state in the hook's process before the hook runs. `out` is the whole stdout."""
        env = dict(_env(self.tmp, self.home), **(extra_env or {}))
        assert env["ENGRAM_HOME"] == str(self.home)
        if setup is None:
            argv = [sys.executable, str(hook)]
        else:
            driver = ("import sys, runpy\nsys.path.insert(0, %r)\nimport engram_state\n%s\n"
                      "runpy.run_path(%r, run_name='__main__')\n" % (str(SRC), setup, str(hook)))
            argv = [sys.executable, "-c", driver]
        text = payload if isinstance(payload, str) else json.dumps(payload)
        done = subprocess.run(argv, input=text, capture_output=True, text=True, env=env, cwd=str(self.tmp),
                              timeout=60)
        assert done.returncode == 0, done.stderr
        assert done.stdout == out
        return done.stderr.splitlines()

    def seed(self, start=SID):
        """Cleanup on the seven dates before today. Nothing may go on them."""
        for before in range(DATES, 0, -1):
            with contextlib.redirect_stderr(io.StringIO()):
                assert self.store.cleanup(start, now=time.time() - before * DAY) == 0

    def note(self):
        return self.home / "state" / "seat" / (SEEN + ".json")

    def noted(self):
        return json.loads(self.note().read_text())["seen"]

    def folder(self, sid=SID):
        return self.home / "state" / "minds" / sid

    def record_file(self, sid=SID):
        return self.folder(sid) / "main" / (TP + ".json")

    def transcript(self, name, days=0):
        path = self.transcripts / name
        path.write_text("words of " + name)
        stamp(path, days)
        return path

    def plant(self, sid, transcript, days=OLD, agent=None):
        """One leaf of `sid` with its record, and the whole session folder `days` old."""
        self.store.write(TP, Mind(sid, agent), {"path": str(transcript)})
        self.age(sid, days)

    def age(self, sid, days):
        top = self.folder(sid)
        for base, dirs, files in os.walk(top):
            for name in dirs + files:
                stamp(Path(base) / name, days)
        stamp(top, days)


def stamp(path, days):
    at = time.time() - days * DAY
    os.utime(path, (at, at), follow_symlinks=False)


def listing(top, skip=()):
    """Every name below `top` with its bytes, mode and mtime. A folder in `skip` and all in it is left out;
    for the folders above one, the mtime is left out too."""
    out = {}
    for base, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if Path(base) / d not in skip]
        for name in dirs + files:
            path = Path(base) / name
            holds_skipped = any(path in s.parents for s in skip)
            mtime = None if holds_skipped else path.stat().st_mtime_ns
            out[str(path.relative_to(top))] = (path.read_bytes() if path.is_file() else None, path.stat().st_mode, mtime)
    return out


@pytest.fixture
def seat(tmp_path):
    return Seat(tmp_path)


def good(path, sid=SID, **extra):
    return dict({"session_id": sid, "transcript_path": str(path), "source": "startup"}, **extra)


# ---------------------------------------------------------------- the record

def test_a_fresh_home_gets_the_record_and_nothing_else_of_the_mind(seat):
    path = seat.transcripts / "not-there-yet.jsonl"
    assert seat.run(good(path)) == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}
    assert sorted(os.listdir(seat.folder())) == ["main"]
    assert sorted(os.listdir(seat.folder() / "main")) == [TP + ".json", TP + ".lock"]


def test_the_same_path_again_is_written_again_and_a_new_one_replaces_it(seat):
    first, second = seat.transcript("one.jsonl"), seat.transcript("two.jsonl")
    seat.run(good(first))
    seat.age(SID, 3)
    assert seat.run(good(first)) == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(first)}
    assert time.time() - seat.record_file().stat().st_mtime < DAY
    assert seat.run(good(second)) == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(second)}


@pytest.mark.parametrize("form", [
    "link/t.jsonl", "transcripts/../transcripts/t.jsonl", "transcripts//./t.jsonl", "transcripts/t.jsonl ",
    "$HOME/~/t.jsonl", "transcripts/caf" + "e\u0301" + ".jsonl", "transcripts/caf" + "\u00e9" + ".jsonl",
    "no-such-folder/t.jsonl",
], ids=["link", "dotdot", "double-slash", "space", "variable", "two-part-letter", "one-part-letter", "no-folder"])
def test_the_path_is_kept_as_it_was_given(seat, form):
    seat.transcript("t.jsonl")
    (seat.tmp / "link").symlink_to(seat.transcripts)
    given = "%s/%s" % (seat.tmp, form)
    assert seat.run(good(given)) == []
    assert json.loads(seat.record_file().read_text()) == {"path": given}


# Cleanup is off here: it stats transcripts by design. The audit hook sees every way to open a file.
_WATCH = """
import os
def seen(how, path):
    if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).endswith('watched.jsonl'):
        sys.stderr.write('TOUCHED by %%s\\n' %% how)
sys.addaudithook(lambda event, args: seen(event, args[0]) if event == 'open' else None)
def watch(name, real):
    def call(path, *a, **k):
        seen(name, path)
        return real(path, *a, **k)
    return call
for name in ('stat', 'lstat', 'access', 'readlink'):
    setattr(os, name, watch(name, getattr(os, name)))
engram_state.cleanup = lambda *a, **k: None
%s
"""


def test_the_transcript_is_neither_opened_nor_statted(seat):
    path = seat.transcript("watched.jsonl")
    assert seat.run(good(path), setup=_WATCH % "") == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}


@pytest.mark.parametrize("touch", ["open(p, 'rb').close()", "os.close(os.open(p, os.O_RDONLY))", "os.stat(p)",
                                   "os.path.exists(p)", "os.path.realpath(p)", "os.access(p, os.R_OK)"])
def test_the_watch_of_the_test_above_sees_a_touch(seat, touch):
    path = seat.transcript("watched.jsonl")
    lines = seat.run(good(path), setup=_WATCH % ("p = %r\n%s" % (str(path), touch)))
    assert lines and all(line.startswith("TOUCHED") for line in lines)


def test_a_corrupt_record_is_replaced(seat):
    path = seat.transcript("t.jsonl")
    seat.run(good(path))
    seat.record_file().write_text("{bad")
    seat.run(good(path))
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}
    assert (seat.folder() / "main" / (TP + ".corrupt")).read_text() == "{bad"


def test_a_session_resumed_after_a_long_pause_keeps_its_folder(seat):
    """Folder and transcript are both 20 days old and the session has not written a word yet when
    another session starts. One start removes nothing, so eight dates follow: they would remove the
    folder if the resume had not made it young."""
    path = seat.transcript("long-trip.jsonl", days=OLD)
    seat.plant("long-trip", path, days=OLD)
    assert seat.run(good(path, sid="long-trip", source="resume")) == []
    assert seat.run(good(seat.transcript("other.jsonl"), sid="other")) == []
    for later in range(DATES + 1):
        assert seat.store.cleanup("other", now=time.time() + later * DAY) == 0
    assert json.loads(seat.record_file("long-trip").read_text()) == {"path": str(path)}


def test_a_session_resumed_after_its_folder_went_starts_afresh(seat):
    """Quiet for long, removed at another session's start, then resumed: a new record, and the
    transcript with its words is still there."""
    path = seat.transcript("long-trip.jsonl", days=OLD)
    seat.plant("long-trip", path)
    seat.seed()
    words = path.read_bytes()
    seat.run(good(seat.transcript("other.jsonl"), sid="other"))
    assert not seat.folder("long-trip").exists()
    assert seat.run(good(path, sid="long-trip", source="resume"), out=_LOST) == []
    assert json.loads(seat.record_file("long-trip").read_text()) == {"path": str(path)}
    assert path.read_bytes() == words
    # its transcript is still weeks old here; the new folder is young, so eight more dates do not remove it
    seat.run(good(seat.transcript("third.jsonl"), sid="third"))
    for later in range(DATES + 1):
        assert seat.store.cleanup("third", now=time.time() + later * DAY) == 0
    assert seat.folder("long-trip").is_dir()


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork", "one-not-known-yet"])
def test_every_source_gives_the_same_result(seat, source):
    path = seat.transcript("t.jsonl")
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    out = _LOST if source in ("resume", "compact") else ""
    assert len(seat.run(good(path, source=source), out=out)) == 1  # the line of the removed folder
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}
    assert not seat.folder("old-one").exists()


_UNUSABLE = [("absent", None), ("null", None), ("number", 4711), ("list", ["/MARKERWORD"]), ("empty", ""),
             ("relative", "MARKERWORD/t.jsonl"), ("nul", "/tmp/MARKERWORD\x00t")]


def _unusable(kind, value):
    payload = {"session_id": SID}
    if kind != "absent":
        payload["transcript_path"] = value
    return payload


@pytest.mark.parametrize("kind,value", _UNUSABLE, ids=[k for k, _ in _UNUSABLE])
def test_an_unusable_path_writes_nothing_and_is_not_shown(seat, kind, value):
    lines = seat.run(_unusable(kind, value))
    assert not (seat.home / "state").exists()
    assert len(lines) == 1 and "no usable transcript path" in lines[0]
    assert "MARKERWORD" not in lines[0] and "4711" not in lines[0]


@pytest.mark.parametrize("kind,value", _UNUSABLE, ids=[k for k, _ in _UNUSABLE])
def test_an_unusable_path_leaves_an_older_record(seat, kind, value):
    seat.run(good(seat.transcript("t.jsonl")))
    stamp(seat.record_file(), 3)
    before = listing(seat.folder())
    seat.run(_unusable(kind, value))
    assert listing(seat.folder()) == before


def test_an_unusable_path_does_not_stop_cleanup(seat):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    lines = seat.run({"session_id": SID, "transcript_path": "relative"})
    assert not seat.folder("old-one").exists()
    assert sum("no usable transcript path" in line for line in lines) == 1


# ---------------------------------------------------------------- whose fire it is

@pytest.mark.parametrize("agent", ["a1", "BAD ID", None], ids=["good", "bad", "null"])
def test_a_helper_fire_does_nothing_at_all(seat, agent):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    path = seat.transcript("t.jsonl")
    before = listing(seat.home)
    assert seat.run(good(path, agent_id=agent)) == []
    assert listing(seat.home) == before


_BAD_INPUT = ["", "not json {", "[1]", '{"transcript_path": "/x"}', '{"session_id": "UPPER", "transcript_path": "/x"}',
              '{"session_id": 5}', "[" * 100000]


@pytest.mark.parametrize("text", _BAD_INPUT, ids=["empty", "not-json", "list", "no-id", "bad-id", "number-id", "deep"])
def test_bad_input_makes_and_removes_nothing(seat, text):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    before = listing(seat.home)
    lines = seat.run(text)
    assert len(lines) == 1 and "no usable session" in lines[0]
    assert listing(seat.home) == before


# ---------------------------------------------------------------- what cleanup may remove

def test_only_the_quiet_session_folder_goes_and_no_transcript_is_touched(seat):
    seat.plant("due", seat.transcript("due.jsonl", days=OLD))
    seat.plant("young-transcript", seat.transcript("young.jsonl"))
    own = seat.transcript("own.jsonl", days=OLD)
    seat.plant(SID, own)  # the starting session's own old folder
    seat.store.write(TP, Mind("helpers", "a1"), {"path": str(seat.transcript("helper-old.jsonl", days=OLD))})
    seat.plant("helpers", seat.transcript("helper-young.jsonl"), agent="a2")
    (seat.home / "other").mkdir()
    (seat.home / "other" / "kept.jsonl").write_text("kept")
    (seat.home / "loose-file").write_text("kept")
    for path in (seat.home / "other" / "kept.jsonl", seat.home / "other", seat.home / "loose-file"):
        stamp(path, 400)

    seat.seed()
    # the second one's record is written again, and the note is written at every start
    skip = (seat.folder("due"), seat.folder(), seat.note().parent)
    before = listing(seat.tmp, skip)
    assert seat.folder("due").is_dir()
    seat.run(good(own))
    assert not seat.folder("due").exists()
    assert listing(seat.tmp, skip) == before
    assert json.loads(seat.record_file().read_text()) == {"path": str(own)}


def test_the_starting_session_keeps_its_old_folder_when_no_record_is_written(seat):
    seat.plant(SID, seat.transcript("own.jsonl", days=OLD))
    seat.seed("someone-else")  # another session's starts, so the folder is noted and this start could remove it
    assert SID in seat.noted()
    before = listing(seat.folder())
    seat.run({"session_id": SID, "transcript_path": "relative"})
    assert listing(seat.folder()) == before


def test_a_transcript_inside_the_folder_under_an_unknown_name_keeps_it(seat):
    seat.store.write(TP, Mind("due"), {"path": "/nowhere"})
    inside = seat.folder("due") / "main" / "conversation.jsonl"
    inside.write_text("words")
    stamp(inside, 400)
    seat.store.write(TP, Mind("due"), {"path": str(inside)})
    seat.age("due", 400)
    seat.seed()
    seat.run(good(seat.transcript("t.jsonl")))
    assert inside.read_text() == "words"


def test_one_fire_stops_at_the_entry_budget(seat):
    old = seat.transcript("old.jsonl", days=OLD)
    for n in range(6):
        seat.plant("due-%d" % n, old)  # four entries each: the folder, main, the record, its lock
    seat.seed()
    seat.run(good(seat.transcript("t.jsonl")), setup="engram_state.CLEANUP_BUDGET = 9")
    assert len([n for n in os.listdir(seat.home / "state" / "minds") if n.startswith("due-")]) == 3


# ---------------------------------------------------------------- failures

def test_a_busy_record_write_still_lets_cleanup_run(seat):
    seat.run(good(seat.transcript("t.jsonl")))
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    fd = os.open(seat.folder(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        new = seat.transcript("new.jsonl")
        began = time.monotonic()
        lines = seat.run(good(new))
        took = time.monotonic() - began
    finally:
        os.close(fd)
    assert took < 5  # the hook is registered with 10 s, and cleanup still has to run in them
    assert json.loads(seat.record_file().read_text()) != {"path": str(new)}
    assert not seat.folder("old-one").exists()
    assert any("StateNotWritten" in line for line in lines)


# Tells the test, by a file, that the write has met `busy` once.
_TELL_BUSY = """
import pathlib
real = engram_state.write
def write(*a, **k):
    try:
        return real(*a, **k)
    except engram_state.StateNotWritten as exc:
        assert exc.status == 'busy'
        pathlib.Path(%r).touch()
        raise
engram_state.write = write
"""


@pytest.mark.parametrize("removed", [False, True], ids=["kept", "removed"])
def test_a_record_write_that_meets_another_cleanup_is_tried_again(seat, removed):
    """Another session's cleanup holds the folder of a session that is just being resumed, and lets it
    be or removes it."""
    path = seat.transcript("long-trip.jsonl", days=OLD)
    seat.plant(SID, path)
    told = seat.tmp / "met-busy"
    fd = os.open(seat.folder(), os.O_RDONLY | os.O_DIRECTORY)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            fire = pool.submit(seat.run, good(path, source="resume"), setup=_TELL_BUSY % str(told))
            limit = time.monotonic() + 30
            while not told.exists() and not fire.done() and time.monotonic() < limit:
                time.sleep(0.005)
            assert told.exists()
            time.sleep(0.2)  # one more try, or a very short wait, is not enough
            if removed:
                shutil.rmtree(seat.folder())
        finally:
            os.close(fd)
        assert fire.result() == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}
    assert time.time() - seat.record_file().stat().st_mtime < DAY


@pytest.mark.parametrize("status", ["unreadable", "corrupt"])
def test_a_record_write_that_fails_for_another_reason_is_tried_once(seat, status):
    count = seat.tmp / "count"
    lines = seat.run(good(seat.transcript("t.jsonl")), setup=(
        "def write(name, *a, **k):\n    open(%r, 'a').write('x')\n"
        "    raise engram_state.StateNotWritten(name, %r)\nengram_state.write = write" % (str(count), status)))
    assert count.read_text() == "x"
    assert len(lines) == 1 and "StateNotWritten" in lines[0]


_RAISE = ("def boom(*a, **k):\n    raise RuntimeError('/MARKERWORD/secret')\n"
          "engram_state.%s = boom")


def test_an_error_in_the_record_step_shows_the_class_only(seat):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    lines = seat.run(good(seat.transcript("t.jsonl")), setup=_RAISE % "write")
    assert any("RuntimeError" in line for line in lines)
    assert not any("MARKERWORD" in line or "Traceback" in line for line in lines)
    assert not seat.folder("old-one").exists()


def test_an_error_in_cleanup_shows_the_class_only(seat):
    path = seat.transcript("t.jsonl")
    lines = seat.run(good(path), setup=_RAISE % "cleanup")
    assert len(lines) == 1 and "RuntimeError" in lines[0]
    assert "MARKERWORD" not in lines[0]
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}


@pytest.mark.parametrize("module", ["raise RuntimeError('/MARKERWORD/secret')", "def broken(:  # MARKERWORD"],
                         ids=["raises", "syntax"])
def test_a_state_module_that_cannot_be_imported_shows_the_class_only(seat, module):
    runtime = seat.tmp / "runtime"
    runtime.mkdir()
    (runtime / "engram_state.py").write_text(module + "\n")
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    before = listing(seat.home)
    lines = seat.run(good(seat.transcript("t.jsonl")), extra_env={"ENGRAM_RUNTIME_DIR": str(runtime)})
    assert len(lines) == 1 and "state module unusable" in lines[0] and "Error" in lines[0]
    assert "MARKERWORD" not in lines[0]
    assert listing(seat.home) == before


def test_a_relative_engram_home_does_nothing(tmp_path):
    seat = Seat(tmp_path)
    seat.home = Path("relative-home")
    lines = seat.run(good(seat.transcript("t.jsonl")))
    assert len(lines) == 1 and "ENGRAM_HOME" in lines[0]
    assert not (tmp_path / "relative-home").exists()


# ---------------------------------------------------------------- layout and registration

def test_the_hook_runs_in_the_flattened_plugin_layout(seat):
    plugin = seat.tmp / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    for source in SRC.glob("*.py"):
        shutil.copy2(source, plugin / source.name)
    for source in (SRC / "hooks" / "claude").glob("*.py"):
        shutil.copy2(source, plugin / "hooks" / source.name)
    path = seat.transcript("t.jsonl")
    assert seat.run(good(path), hook=plugin / "hooks" / HOOK_NAME) == []
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}


def test_hooks_json_registers_the_hook_once_and_last_under_session_start():
    config = json.loads((SRC / "hooks" / "hooks.json").read_text())["hooks"]
    found = [(event, hook) for event, groups in config.items() for group in groups for hook in group["hooks"]
             if HOOK_NAME in hook["command"]]
    assert [event for event, _ in found] == ["SessionStart"]
    hook = found[0][1]
    assert hook["timeout"] == 10
    assert hook["command"] == '{{PYTHON}} "${CLAUDE_PLUGIN_ROOT}/hooks/%s"' % HOOK_NAME
    assert config["SessionStart"][-1]["hooks"][-1] == hook


def test_the_session_start_hook_does_not_import_the_state_module():
    tree = ast.parse((SRC / "hooks" / "claude" / "engram-session-start-hook.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
    assert "engram_state" not in names


# ---------------------------------------------------------------- dates with a look

_SHIFT = """import os, time
_real = time.time
_off = float(os.environ.get("TEST_CLOCK_DAYS", "0")) * 86400
time.time = lambda: _real() + _off
"""


def test_through_the_hook_on_eight_dates_of_a_shifted_clock(seat):
    """The hook as its own process, its clock set by a sitecustomize.py of the test's own."""
    shim = seat.tmp / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(_SHIFT)
    seat.plant("old-one", seat.transcript("old.jsonl", days=20), days=20)
    path = seat.transcript("t.jsonl")

    def start(day):
        return seat.run(good(path), extra_env={"PYTHONPATH": str(shim), "TEST_CLOCK_DAYS": str(day)})

    for day in range(DATES):
        assert start(day) == []
        assert seat.folder("old-one").is_dir()
        assert seat.noted()["old-one"][2] == day  # the shift is seen: each start is a new date
    lines = start(DATES)
    assert len(lines) == 1 and "removed a session folder: transcript unchanged, quiet 27 days" in lines[0]
    assert not seat.folder("old-one").exists() and seat.noted() == {}


@pytest.mark.parametrize("how", ["missing", "corrupt", "unreadable", "locked"])
def test_a_note_that_cannot_be_used_removes_nothing_and_the_record_is_written(seat, how):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    assert seat.noted()["old-one"][2] == 6
    path = seat.transcript("t.jsonl")
    fd = None
    if how == "missing":
        seat.note().unlink()
    elif how == "corrupt":
        seat.note().write_text("{bad")
    elif how == "unreadable":
        seat.note().unlink()
        seat.note().mkdir()
    else:
        fd = os.open(seat.note().parent / (SEEN + ".lock"), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        lines = seat.run(good(path))
    finally:
        if fd is not None:
            os.close(fd)
    assert seat.folder("old-one").is_dir()
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}
    assert len(lines) == (0 if how == "missing" else 1), lines


@pytest.mark.parametrize("eighth", [True, False], ids=["on-the-eighth-date", "on-an-earlier-date"])
def test_two_hooks_at_one_time(seat, eighth):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    if eighth:
        seat.seed()
    else:
        seat.store.cleanup("zzzz", now=time.time() - DAY)
    path = seat.transcript("t.jsonl")
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        fires = [pool.submit(seat.run, good(path, sid="start-%d" % i)) for i in range(2)]
        lines = [line for fire in fires for line in fire.result()]  # run() holds each to exit 0
    if eighth:
        assert not seat.folder("old-one").exists()
        assert sum("removed a session folder" in line for line in lines) == 1
    else:
        assert seat.noted()["old-one"][2] == 1


def test_a_helper_fire_leaves_the_note_as_it_is(seat):
    seat.plant("old-one", seat.transcript("old.jsonl", days=OLD))
    seat.seed()
    before = seat.note().read_bytes()
    assert seat.run(good(seat.transcript("t.jsonl"), agent_id="a1")) == []
    assert seat.note().read_bytes() == before and seat.folder("old-one").is_dir()


# ---------------------------------------------------------------- where the path comes from

# The hook's path is replaced, to see that it asks the module for it and with which word for the harness.
_ASK = """
def ask(payload, harness):
    sys.stderr.write('asked %r %r\\n' % (harness, payload.get('source')))
    return '/made/up/answer.jsonl'
engram_state.transcript_path_of = ask
engram_state.cleanup = lambda *a, **k: None
"""


def _plugin(seat, platform):
    plugin = seat.tmp / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    for source in SRC.glob("*.py"):
        shutil.copy2(source, plugin / source.name)
    for source in (SRC / "hooks" / "claude").glob("*.py"):
        shutil.copy2(source, plugin / "hooks" / source.name)
    (plugin / "platform.json").write_text(json.dumps({"platform": platform}))
    return plugin / "hooks" / HOOK_NAME


@pytest.mark.parametrize("platform", ["claude-code", "codex"])
def test_the_hook_takes_the_path_from_the_module_with_the_harness_of_the_build(seat, platform):
    hook = _plugin(seat, platform)
    lines = seat.run(good(seat.transcript("t.jsonl")), hook=hook, setup=_ASK)
    assert lines == ["asked %r 'startup'" % platform]
    assert json.loads(seat.record_file().read_text()) == {"path": "/made/up/answer.jsonl"}


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_the_built_hook_writes_the_given_path_of_a_main_mind(seat, source):
    path = seat.transcript("t.jsonl")
    (seat.tmp / "link").symlink_to(seat.transcripts)
    given = str(seat.tmp / "link" / "t.jsonl")
    extra = {"source": source, "agent_transcript_path": "/another.jsonl"}
    out = _LOST if source in ("resume", "compact") else ""
    assert seat.run(good(given, **extra), hook=_plugin(seat, "claude-code"), out=out) == []
    assert json.loads(seat.record_file().read_text()) == {"path": given}


# ---------------------------------------------------------------- the two lines to the agent

_HOSTILE = 'a "quote"\nand a {brace} }] %s {0}'


def _said(seat, payload, **kw):
    """The whole stdout of one start, byte for byte. Exit 0."""
    env = dict(_env(seat.tmp, seat.home), **kw.pop("extra_env", {}))
    assert env["ENGRAM_HOME"] == str(seat.home)
    hook = kw.pop("hook", HOOK)
    setup = kw.pop("setup", None)
    argv = [sys.executable, str(hook)]
    if setup is not None:
        argv = [sys.executable, "-c", "import sys, runpy\nsys.path.insert(0, %r)\nimport engram_state\n%s\n"
                "runpy.run_path(%r, run_name='__main__')\n" % (str(SRC), setup, str(hook))]
    done = subprocess.run(argv, input=json.dumps(payload).encode(), capture_output=True, env=env,
                          cwd=str(seat.tmp), timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.decode()


def _record_as(seat, kind, path):
    if kind == "right":
        seat.store.write(TP, Mind(SID), {"path": str(path)})
    elif kind == "corrupt":
        seat.record_file().parent.mkdir(parents=True)
        seat.record_file().write_text("{bad")
    elif kind == "unreadable":
        seat.record_file().mkdir(parents=True)


@pytest.mark.parametrize("record", ["missing", "right", "corrupt", "unreadable"])
@pytest.mark.parametrize("memory", [False, True], ids=["no-memory", "memory"])
@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork", "new-one", None, ["resume"]])
def test_the_lost_line(seat, source, memory, record):
    path = seat.transcript("t.jsonl")
    _record_as(seat, record, path)
    if memory:  # it can be there without a record: no path was named when it was saved
        seat.store.write("in-turn-recall", Mind(SID), {"last_fire_ts": 1, "terms": [], "ids": []})
    want = _LOST if record == "missing" and not memory and source in ("resume", "compact") else ""
    assert _said(seat, good(path, source=source)) == want


def test_the_lost_line_is_not_said_at_the_second_start(seat):
    path = seat.transcript("t.jsonl")
    assert _said(seat, good(path, source="resume")) == _LOST
    assert _said(seat, good(path, source="resume")) == ""


def test_the_lost_line_is_said_when_the_record_cannot_be_written(seat):
    setup = ("def write(name, *a, **k):\n    raise engram_state.StateNotWritten(name, 'busy')\n"
             "engram_state.write = write")
    assert _said(seat, good(seat.transcript("t.jsonl"), source="compact"), setup=setup) == _LOST
    assert not seat.record_file().exists()


def test_the_record_is_not_written_before_the_line_is_decided(seat):
    setup = ("real = engram_state.write\ndef write(*a, **k):\n    sys.stdout.write('WRITE\\n')\n"
             "    return real(*a, **k)\nengram_state.write = write")
    out = _said(seat, good(seat.transcript("t.jsonl"), source="resume"), setup=setup)
    assert out == _LOST + "WRITE\n"


@pytest.mark.parametrize("record", ["missing", "right", "corrupt", "unreadable"])
@pytest.mark.parametrize("memory", [False, True], ids=["no-memory", "memory"])
@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork", "new-one"])
def test_the_lines_of_a_mind_without_a_path(seat, source, memory, record):
    _record_as(seat, record, seat.transcript("t.jsonl"))
    if memory:
        seat.store.write("in-turn-recall", Mind(SID), {"last_fire_ts": 1, "terms": [], "ids": []})
    want = ""
    if record == "missing" and source in ("startup", "clear", "fork"):
        want = _NO_TRANSCRIPT
    elif record == "missing" and source in ("resume", "compact") and not memory:
        want = _LOST
    assert _said(seat, {"session_id": SID, "transcript_path": None, "source": source}) == want


def test_a_memory_that_cannot_be_read_is_not_a_lost_one(seat):
    (seat.folder() / "main" / "in-turn-recall.json").mkdir(parents=True)
    assert _said(seat, {"session_id": SID, "source": "resume"}) == ""


@pytest.mark.parametrize("payload,want", [
    ({"session_id": SID, "transcript_path": "/x/" + _HOSTILE, "source": "resume"}, _LOST),
    ({"session_id": SID, "transcript_path": _HOSTILE, "source": "startup"}, _NO_TRANSCRIPT),
    ({"session_id": _HOSTILE, "transcript_path": "/x/" + _HOSTILE, "source": "resume"}, ""),
    ({"session_id": _HOSTILE, "transcript_path": _HOSTILE, "source": "startup"}, ""),
], ids=["lost", "no-transcript", "bad-id-lost", "bad-id-no-transcript"])
def test_nothing_of_the_payload_enters_a_line(seat, payload, want):
    payload = dict(payload, cwd=_HOSTILE, model=_HOSTILE)
    out = _said(seat, payload)
    assert out == want
    if want:
        json.loads(out)


@pytest.mark.parametrize("source", ["startup", "resume", "compact"])
def test_a_helper_is_told_nothing(seat, source):
    assert _said(seat, {"session_id": SID, "agent_id": "a1", "source": source}) == ""


@pytest.mark.parametrize("platform", ["claude-code", "codex"])
def test_the_line_is_decided_with_the_path_of_the_module(seat, platform):
    setup = ("def ask(payload, harness):\n    sys.stderr.write('asked %r\\n' % harness)\n    return None\n"
             "engram_state.transcript_path_of = ask")
    hook = _plugin(seat, platform)
    out = _said(seat, good(seat.transcript("t.jsonl"), source="startup"), hook=hook, setup=setup)
    assert out == _NO_TRANSCRIPT


def test_an_error_while_looking_shows_no_line_and_still_writes_the_record(seat):
    path = seat.transcript("t.jsonl")
    lines = seat.run(good(path, source="resume"), setup=_RAISE % "read")
    assert any("RuntimeError" in line for line in lines)
    assert not any("MARKERWORD" in line for line in lines)
    assert json.loads(seat.record_file().read_text()) == {"path": str(path)}


def test_the_list_names_the_writers_of_the_record():
    entry = next(e for e in engram_state.STATES if e["name"] == TP)
    # _hooklib.py: the shown record of a mind asks `prepare` first (engram 5368)
    assert entry["writers"] == ["hooks/claude/" + HOOK_NAME, "hooks/claude/engram-lesson-tripwire-hook.py",
                                "hooks/claude/_hooklib.py"]
