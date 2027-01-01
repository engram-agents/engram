"""The deference note belongs to the session whose reply it describes (part of #5441).

Contract:

* A hook takes the place of the note from its payload alone. A usable session id and a state module
  that loads: the session's own folder, `state/minds/<id>/main/`. Else: the old file
  `deference-detected.json`, as before. A payload with an `agent_id` key: no place at all.
* Emptying reads first and creates nothing for a session that never had a note.
* The stop hook writes and empties its own note only, and never touches the old file.
* The prompt hook shows its own note only, and only in a loop. A leftover old file is deleted unshown
  by a session with a note place of its own, unless the loop is another session's.
* A broken note is emptied and never shown. No failure of the state code changes what a hook prints.

Every case runs the real hook files, engram-deference-detector-stop.py and
engram-deference-detector-prompt.py, as processes with a temporary HOME and ENGRAM_HOME. Both names
and _hooklib.py are written here so that a change of any of them selects this file.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
STOP = "engram-deference-detector-stop.py"
PROMPT = "engram-deference-detector-prompt.py"

A = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
B = "f9e8d7c6-b5a4-4392-8170-6f5e4d3c2b1a"
MATCH_A = "Should I proceed with the zzALPHAzz step?"
MATCH_B = "Should I proceed with the zzBRAVOzz step?"
NO_MATCH = "Done."
ABSENT = object()
BAD_IDS = {"missing": ABSENT, "empty": "", "unknown": "unknown", "upper-case": A.upper(), "path": "../x"}


# --- the home and the hooks -------------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    path = tmp_path / "eg"
    path.mkdir()
    (path / "transcript.jsonl").write_text("{}\n")
    _loop(path)
    return path


def _loop(home, owner=None):
    data = {"kind": "heartbeat"}
    if owner is not None:
        data["owner_session"] = owner
    (home / "loop-mode.json").write_text(json.dumps(data))


def _no_loop(home):
    (home / "loop-mode.json").unlink()


def _run(hook, home, payload, src=SRC):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home.parent),
           "ENGRAM_HOME": str(home), "TMPDIR": str(home.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, str(src / "hooks" / "claude" / hook)], env=env,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                          cwd=str(home.parent))
    assert done.returncode == 0, done.stderr
    assert "Traceback" not in done.stderr, done.stderr
    return done


def _payload(home, sid, **extra):
    data = {"transcript_path": str(home / "transcript.jsonl"), **extra}
    if sid is not ABSENT:
        data["session_id"] = sid
    return data


def stop(home, sid, message=MATCH_A, src=SRC, **extra):
    return _run(STOP, home, _payload(home, sid, last_assistant_message=message, **extra), src)


def prompt(home, sid, text="<loop-wake> go", src=SRC, **extra):
    """What the prompt hook adds to the context; "" for nothing."""
    out = _run(PROMPT, home, _payload(home, sid, prompt=text, **extra), src).stdout
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""


def own(home, sid):
    return home / "state" / "minds" / sid / "main" / "deference-detected.json"


def old(home):
    return home / "deference-detected.json"


def _note(path):
    return json.loads(path.read_text()) if path.exists() else None


def _pending(path):
    return bool((_note(path) or {}).get("pending"))


def _folder(home, sid):
    return home / "state" / "minds" / sid


def _put_old(home, word="zzOLDzz", **over):
    note = {"pending": True, "hit_count": 3, "unique_labels": 1,
            "hits": [{"label": "should-i-q", "snippet": word}], **over}
    old(home).write_text(json.dumps(note))


def _put_own(home, sid, text):
    path = own(home, sid)
    for folder in (home / "state", home / "state" / "minds", _folder(home, sid), path.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)


def _log(home):
    path = home / "deference-detector.log"
    return path.read_text().splitlines() if path.exists() else []


def _parse(lines, tmp_path):
    spec = importlib.util.spec_from_file_location("baseline_5441", SRC / "tools" / "deference_baseline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "parsed.log"
    path.write_text("".join(line + "\n" for line in lines))
    return module._parse_log(path)


# --- rows 1 to 5: two sessions ----------------------------------------------------------------

def test_the_note_lies_in_its_own_session_folder(home):
    stop(home, A)
    assert _pending(own(home, A)) and not old(home).exists()
    assert stat.S_IMODE(own(home, A).stat().st_mode) == 0o600
    assert stat.S_IMODE(own(home, A).parent.stat().st_mode) == 0o700


def test_row_1_and_2_another_session_sees_nothing_and_the_owner_sees_it_once(home):
    _loop(home, A)
    stop(home, A)
    before = own(home, A).read_bytes()
    assert prompt(home, B) == ""
    assert own(home, A).read_bytes() == before
    assert not _folder(home, B).exists()
    assert "zzALPHAzz" in prompt(home, A)
    assert _note(own(home, A)) == {}
    assert prompt(home, A) == ""


def test_row_3_each_session_is_shown_its_own(home):
    _loop(home, A)
    stop(home, A)
    _loop(home, B)
    stop(home, B, MATCH_B)
    assert _pending(own(home, A)) and _pending(own(home, B))
    shown = prompt(home, B)
    assert "zzBRAVOzz" in shown and "zzALPHAzz" not in shown
    assert _pending(own(home, A))


def test_row_4_a_reply_without_a_match_leaves_the_others_note(home):
    _loop(home, A)
    stop(home, A)
    before = own(home, A).read_bytes()
    _loop(home, B)
    stop(home, B, NO_MATCH)
    assert own(home, A).read_bytes() == before
    assert not _folder(home, B).exists()


@pytest.mark.parametrize("lost", ["no-marker", "anothers"])
def test_row_5_a_session_that_lost_the_loop_shows_nothing_and_empties(home, lost):
    _loop(home, A)
    stop(home, A)
    _no_loop(home) if lost == "no-marker" else _loop(home, B)
    assert prompt(home, A) == ""
    assert _note(own(home, A)) == {}


def test_a_reply_without_a_match_empties_the_own_note(home):
    stop(home, A)
    stop(home, A, NO_MATCH)
    assert _note(own(home, A)) == {}
    assert prompt(home, A) == ""


# --- row 6: cleanup ---------------------------------------------------------------------------

def test_row_6_an_ended_sessions_folder_goes_and_nobody_was_shown_the_note(home, monkeypatch):
    stop(home, A)
    monkeypatch.syspath_prepend(str(SRC))
    import engram_state

    store = engram_state.StateStore(str(home))
    start = time.time()
    for day in range(15, 22):
        store.cleanup(B, now=start + day * 86400)
    assert _pending(own(home, A)), "one date earlier the folder is still there"
    assert prompt(home, B) == ""
    store.cleanup(B, now=start + 22 * 86400)
    assert not _folder(home, A).exists()
    assert prompt(home, B) == ""


# --- row 7: the old place ---------------------------------------------------------------------

@pytest.mark.parametrize("sid", list(BAD_IDS.values()), ids=list(BAD_IDS))
def test_row_7_without_a_usable_id_the_old_file_is_used(home, sid):
    stop(home, sid)
    assert _pending(old(home))
    assert not (home / "state" / "minds").exists()
    assert "zzALPHAzz" in prompt(home, sid)
    assert not old(home).exists()
    assert not (home / "state" / "minds").exists()
    stop(home, sid)
    stop(home, sid, NO_MATCH)
    assert not old(home).exists()
    assert not (home / "state" / "minds").exists()


def test_the_old_file_is_for_its_user_only(home):
    before = os.umask(0o022)
    try:
        stop(home, ABSENT)
    finally:
        os.umask(before)
    assert stat.S_IMODE(old(home).stat().st_mode) == 0o600


def test_the_text_is_the_same_from_either_place(home):
    stop(home, ABSENT)
    from_old = prompt(home, ABSENT)
    stop(home, A)
    assert prompt(home, A) == from_old != ""


def _copy(tmp_path, name, fault=None):
    """A copy of the source tree; `fault` is added to (or replaces) its state module. The copy keeps
    the `src/engram` path, which is how the hooks of a checkout find their runtime modules."""
    tree = tmp_path / name / "src" / "engram"
    shutil.copytree(SRC, tree, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
    if fault is not None:
        mode, text = fault
        module = tree / "engram_state.py"
        module.write_text(text if mode == "replace" else module.read_text() + "\n" + text + "\n")
    return tree


def test_row_7_without_the_state_module_the_old_file_is_used(home, tmp_path):
    sound = _copy(tmp_path, "sound")
    stop(home, A, src=sound)
    assert _pending(own(home, A)), "control: the sound copy uses the own place"
    assert "zzALPHAzz" in prompt(home, A, src=sound)

    broken = _copy(tmp_path, "broken", ("replace", "raise RuntimeError('planted')\n"))
    shutil.rmtree(home / "state")
    stop(home, A, src=broken)
    assert _pending(old(home)) and not (home / "state" / "minds").exists()
    assert "zzALPHAzz" in prompt(home, A, src=broken)
    assert not old(home).exists() and not (home / "state" / "minds").exists()


FAULTS = {
    "read": "def _f(*a, **k): raise RuntimeError('planted')\nStateStore.read = _f",
    "write": "def _f(*a, **k): raise RuntimeError('planted')\nStateStore.write = _f",
    "prepare": "def _f(*a, **k): raise RuntimeError('planted')\nStateStore.prepare = _f",
    "store": "def _f(*a, **k): raise RuntimeError('planted')\nStateStore.__init__ = _f",
}


@pytest.mark.parametrize("fault", list(FAULTS))
def test_a_failing_state_call_changes_no_output(home, tmp_path, fault):
    sound = _copy(tmp_path, "sound")
    stop(home, A, src=sound)
    shown = prompt(home, A, src=sound)
    assert "zzALPHAzz" in shown, "control"

    stop(home, A)
    tree = _copy(tmp_path, "faulty", ("add", FAULTS[fault]))
    _put_old(home)
    got = prompt(home, A, src=tree)
    # a note that can be read is shown as before, also when it cannot be emptied
    assert got == (shown if fault in ("write", "prepare") else "")
    assert not old(home).exists()
    assert stop(home, A, src=tree).stdout == ""
    assert not old(home).exists()
    assert "Detected" in _log(home)[-1]


# --- row 8 and R4: a leftover in the old place ------------------------------------------------

@pytest.mark.parametrize("with_own", [False, True], ids=["alone", "beside-an-own-note"])
def test_row_8_a_leftover_is_deleted_unshown_and_logged(home, tmp_path, with_own):
    if with_own:
        stop(home, A)
    _put_old(home)
    before = _log(home)
    shown = prompt(home, A)
    assert "zzOLDzz" not in shown
    assert ("zzALPHAzz" in shown) is with_own
    assert not old(home).exists()
    added = _log(home)[len(before):]
    assert len(added) == 1, added
    assert added[0].startswith("[") and added[0].endswith("] Leftover note deleted unshown: 3 hit(s)"), added
    assert _parse(before + added, tmp_path) == _parse(before, tmp_path)


@pytest.mark.parametrize("content", ["{broken", "[1]", '{"hit_count": "zzOLDzz"}'])
def test_a_broken_leftover_leaves_no_word_in_the_log(home, content):
    old(home).write_text(content)
    assert prompt(home, A) == ""
    assert not old(home).exists()
    assert _log(home)[-1].endswith("] Leftover note deleted unshown: ? hit(s)"), _log(home)


def test_a_leftover_that_cannot_be_deleted_is_not_logged_as_deleted(home):
    stop(home, A)
    old(home).mkdir()
    before = _log(home)
    assert "zzALPHAzz" in prompt(home, A)
    assert old(home).is_dir() and _log(home) == before


def test_a_log_that_cannot_be_written_changes_nothing(home):
    stop(home, A, NO_MATCH)
    (home / "deference-detector.log").unlink()
    (home / "deference-detector.log").mkdir()
    stop(home, A)
    _put_old(home)
    assert "zzALPHAzz" in prompt(home, A)
    assert not old(home).exists()


def test_without_a_loop_the_leftover_goes_without_a_line(home):
    _no_loop(home)
    _put_old(home)
    assert prompt(home, A) == ""
    assert not old(home).exists() and _log(home) == []


def test_under_anothers_loop_the_leftover_stays(home):
    _loop(home, B)
    _put_old(home)
    before = old(home).read_bytes()
    assert prompt(home, A) == ""
    assert old(home).read_bytes() == before


@pytest.mark.parametrize("message", [MATCH_A, NO_MATCH], ids=["match", "no-match"])
def test_a_stop_with_a_good_id_leaves_the_old_file(home, message):
    _put_old(home)
    before = old(home).read_bytes()
    stop(home, A, message)
    assert old(home).read_bytes() == before


# --- row 9 and 12: the note is dropped --------------------------------------------------------

@pytest.mark.parametrize("recorded", [False, True], ids=["new-session", "with-a-record"])
def test_row_9_a_locked_folder_drops_the_note(home, recorded):
    if recorded:
        stop(home, A)
        prompt(home, A)
    else:
        for folder in (home / "state", home / "state" / "minds", _folder(home, A)):
            folder.mkdir(mode=0o700)
    fd = os.open(_folder(home, A), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        stop(home, A)
    finally:
        os.close(fd)
    assert not _pending(own(home, A)) and not old(home).exists()


def test_row_12_no_record_and_no_transcript_path_drops_the_note(home):
    _put_old(home)
    before = old(home).read_bytes()
    _run(STOP, home, {"session_id": A, "last_assistant_message": MATCH_A})
    assert not own(home, A).exists() and old(home).read_bytes() == before


# --- rows 10 and 11 ---------------------------------------------------------------------------

def test_row_10_a_person_typing_in_another_session_quiets_the_detector(home):
    prompt(home, B, text="what is the state?")
    stop(home, A)
    assert not own(home, A).exists() and not old(home).exists()
    assert "cooldown" in _log(home)[-1]


def test_row_11_no_folder_for_a_session_without_a_note(home):
    stop(home, A, NO_MATCH)
    assert prompt(home, A) == ""
    assert not _folder(home, A).exists()
    _no_loop(home)
    assert prompt(home, A) == ""
    assert not _folder(home, A).exists()


# --- a helper ---------------------------------------------------------------------------------

@pytest.mark.parametrize("agent", ["agent1", "../x", None], ids=["good", "bad", "null"])
@pytest.mark.parametrize("message", [MATCH_B, NO_MATCH], ids=["match", "no-match"])
def test_a_helpers_stop_writes_and_deletes_nothing(home, agent, message):
    stop(home, A)
    _put_old(home)
    before = own(home, A).read_bytes(), old(home).read_bytes()
    stop(home, A, message, agent_id=agent)
    assert (own(home, A).read_bytes(), old(home).read_bytes()) == before
    assert sorted(p.name for p in _folder(home, A).iterdir()) == ["main"]


@pytest.mark.parametrize("loop", [True, False], ids=["loop", "no-loop"])
def test_a_helpers_prompt_shows_and_deletes_nothing(home, loop):
    stop(home, A)
    _put_old(home)
    before = own(home, A).read_bytes(), old(home).read_bytes()
    if not loop:
        _no_loop(home)
    assert prompt(home, A, agent_id="agent1") == ""
    assert (own(home, A).read_bytes(), old(home).read_bytes()) == before


def test_a_helpers_payload_without_a_session_id_touches_nothing(home):
    _put_old(home)
    before = old(home).read_bytes()
    assert prompt(home, ABSENT, agent_id="agent1") == ""
    stop(home, ABSENT, NO_MATCH, agent_id="agent1")
    assert old(home).read_bytes() == before


# --- R5: a broken own note --------------------------------------------------------------------

BROKEN = {
    "not-json": "{zzBADzz",
    "a-list": '[{"snippet": "zzBADzz"}]',
    "hits-a-string": '{"pending": true, "hits": "zzBADzz"}',
    "hits-a-number-not-pending": '{"hits": 7}',
    "a-hit-that-is-no-object": '{"pending": true, "hits": ["zzBADzz"]}',
    "a-snippet-that-is-no-text": '{"pending": true, "hits": [{"snippet": 7}]}',
    "no-hits": '{"pending": true, "hits": []}',
    "too-large": '{"pending": true, "hits": [{"snippet": "' + "z" * 70000 + '"}]}',
}


@pytest.mark.parametrize("text", list(BROKEN.values()), ids=list(BROKEN))
def test_a_broken_own_note_is_emptied_and_never_shown(home, text):
    _put_own(home, A, text)
    assert prompt(home, A) == ""
    assert _note(own(home, A)) == {}


DEEP = "[" * 100_000 + "]" * 100_000
OLD_BROKEN = {k: v for k, v in BROKEN.items() if k not in ("too-large", "hits-a-number-not-pending")} | {"deep": DEEP}


@pytest.mark.parametrize("text", list(OLD_BROKEN.values()), ids=list(OLD_BROKEN))
def test_a_broken_old_file_is_deleted_and_never_shown(home, text):
    old(home).write_text(text)
    assert prompt(home, ABSENT) == ""
    assert not old(home).exists()


@pytest.mark.parametrize("module", [True, False], ids=["with-the-module", "without-it"])
@pytest.mark.parametrize("marker", ['{"loop_prompt": 5}', '{"loop_prompt": ["x"]}', DEEP],
                         ids=["number", "list", "deep"])
def test_a_loop_prompt_that_is_no_text_is_no_loop_prompt(home, tmp_path, marker, module):
    """The hook still reads the prompt as a person's: it writes the cooldown."""
    src = SRC if module else _copy(tmp_path, "no-module")
    if not module:
        (src / "engram_loop_marker.py").unlink()
    (home / "loop-mode.json").write_text(marker)
    assert prompt(home, A, text="hello", src=src) == ""
    assert (home / "deference-cooldown-at.txt").exists()


def test_a_reply_without_a_match_empties_a_broken_note(home):
    _put_own(home, A, "{broken")
    stop(home, A, NO_MATCH)
    assert _note(own(home, A)) == {}


# --- what one session may open ----------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a folder of mode 0000")
def test_a_prompt_opens_nothing_in_the_others_folder(home):
    stop(home, B, MATCH_B)
    stop(home, A)
    want = _run(PROMPT, home, _payload(home, B, prompt="<loop-wake> go"))
    stop(home, B, MATCH_B)
    folder = _folder(home, A)
    folder.chmod(0)
    try:
        got = _run(PROMPT, home, _payload(home, B, prompt="<loop-wake> go"))
        assert stat.S_IMODE(folder.stat().st_mode) == 0
    finally:
        folder.chmod(0o700)
    assert (got.stdout, got.stderr) == (want.stdout, "") and "zzBRAVOzz" in got.stdout


# --- R6: the cooldown stays one for the seat --------------------------------------------------

def test_the_cooldown_entry_is_seat_state_and_keeps_its_file():
    spec = importlib.util.spec_from_file_location("state_list_5441", SRC / "engram_state_list.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    entry = next(e for e in module.STATES if e["name"] == "deference-cooldown-at")
    assert (entry["scope"], entry["where"]) == ("seat", "deference-cooldown-at.txt")


# --- a payload that is not an object (#5451) ----------------------------------------------------

NOT_OBJECTS = {"list": "[1]", "number": "5", "text": '"x"', "null": "null",
               "deep": "[" * 200_000 + "]" * 200_000}


@pytest.mark.parametrize("in_loop", [True, False], ids=["loop", "no-loop"])
@pytest.mark.parametrize("raw", list(NOT_OBJECTS.values()), ids=list(NOT_OBJECTS))
def test_the_stop_hook_ends_quietly_on_json_that_is_no_object(home, raw, in_loop):
    if not in_loop:
        _no_loop(home)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home.parent),
           "ENGRAM_HOME": str(home), "TMPDIR": str(home.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, str(SRC / "hooks" / "claude" / STOP)], env=env, input=raw,
                          capture_output=True, text=True, timeout=30, cwd=str(home.parent))
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert not old(home).exists()
