"""The loop marker has an owner, and the readers look at it (part of #5368).

Contract (each group of cells is one clause):

* Only two known, different ids make a session "other".  A marker with no owner, a session with no
  id, a marker that cannot be read: the marker is honoured as before.  compact-request is given its
  id by hand: it refuses a missing one, or one that is not a full id, before it looks at the marker.
* "other": the drowsiness banner, the deference Stop hook and the loop-arm Stop hook behave as with
  no marker; compact-request refuses the marker as a wake and says that this session has no loop.
* The session-start line and the loop-wake line say whose the marker is and how to take it over,
  and never carry its text.
* No reader follows a link at the marker path or blocks on a FIFO there.

Every reader runs as the real hook or tool, in a subprocess, with a temporary HOME and ENGRAM_HOME.
The expected output of a case is taken from a run of the same reader on the same marker without an
owner (or with no marker), never from a copied text.

The hooks reach the shared read through _hooklib.py, and the banner is made in context_tracker.py.  They
are named here so that a change of either selects this file: an existing hook's row in the test map stays
as it is (test_model_gate_4596.py).
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"

# full ids: compact-request accepts only that form
ME = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
THEM = "f9e8d7c6-b5a4-4392-8170-6f5e4d3c2b1a"
EMPTY_MARKER = "⟦ENGRAM⟧⟦/ENGRAM⟧"
ABSENT = object()
NO_MARKER = object()
SECRETS = ("zzTOPICzz", "zzINSTRzz", "zzSTATEzz", "zzREASONzz", "zzPROMPTzz")
CHECKPOINT = "2020-01-01T00:00:00"
OLD = 1_600_000_000
OLD_STAMP = "2020-09-13T12:26:40Z"
ARM_STATE = ".loop-arm-nudge-last-fire.json"
QUIET_STATE = ".quiet-wake-counter.json"


# --- the home -------------------------------------------------------------------------------

def _marker(owner=ABSENT, **extra):
    data = {"kind": "heartbeat", "pacer": "scheduleWakeup", "cadence_seconds": 900,
            "loop_prompt": "zzPROMPTzz", "topic": "zzTOPICzz", "instructions": "zzINSTRzz",
            "state": "zzSTATEzz",
            "claimed": {"from": None, "to": "x", "at": OLD_STAMP, "reason": "zzREASONzz"}}
    if owner is not ABSENT:
        data["owner_session"] = owner
    data.update(extra)
    return data


def _home(tmp_path, owner=NO_MARKER, name="eg"):
    home = tmp_path / name / "eg"
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"cadence": {"drowsiness_ceiling_tokens": 100_000}}))
    if owner is not NO_MARKER:
        marker = home / "loop-mode.json"
        marker.write_text(json.dumps(_marker(owner)))
        os.utime(marker, (OLD, OLD))
    return home


def _transcript(home, tokens):
    path = home.parent / f"t-{tokens}.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": tokens}}}) + "\n")
    return str(path)


def _env(home, **extra):
    """Nothing is inherited but PATH: no session id, no plugin root, no seat's home."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home.parent),
           "ENGRAM_HOME": str(home), "TMPDIR": str(home.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(extra)
    return env


def _run(script, home, payload=None, args=(), env=None, cwd=None):
    assert env is None or env.get("ENGRAM_HOME"), "without ENGRAM_HOME the script would use the seat's real data"
    return subprocess.run([sys.executable, str(script), *args], env=env or _env(home),
                          input="" if payload is None else json.dumps(payload),
                          capture_output=True, text=True, timeout=30, cwd=str(cwd or home.parent))


def _payload(sid, **extra):
    if sid is not None:
        extra["session_id"] = sid
    return extra


def _norm(text, home):
    text = text.replace(str(home), "<HOME>").replace(str(home.parent), "<UP>")
    return re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)?", "<T>", text)


def _hook(src, name):
    return src / "hooks" / "claude" / name


# --- the readers: each returns what a person or the next hook can observe --------------------

def banner_hook(home, sid, src=SRC, tokens=99_000, env=None):
    r = _run(_hook(src, "context_tracker_hook.py"), home,
             _payload(sid, transcript_path=_transcript(home, tokens)), env=env)
    return r.returncode, _norm(r.stdout, home)


def _context(stdout):
    if not stdout.strip():
        return ""
    return json.loads(stdout).get("hookSpecificOutput", {}).get("additionalContext", "")


def banner_surface(home, sid, src=SRC, tokens=99_000, env=None):
    r = _run(_hook(src, "engram-surface-hook.py"), home,
             _payload(sid, prompt="hello " + EMPTY_MARKER, transcript_path=_transcript(home, tokens)), env=env)
    text = _context(r.stdout)
    assert "[Drowsiness" in text, (r.stdout, r.stderr)
    return r.returncode, _norm(text[text.index("[Drowsiness"):], home)


def deference(home, sid, src=SRC, message="Let me know if you want me to run it. Should I proceed?", env=None):
    # a session with an id keeps its note in its own folder (#5441), one without in the old file
    pending = home / "state" / "minds" / sid / "main" / "deference-detected.json" if sid else \
        home / "deference-detected.json"
    r = _run(_hook(src, "engram-deference-detector-stop.py"), home,
             _payload(sid, last_assistant_message=message, transcript_path=_transcript(home, 10)), env=env)
    hits = json.loads(pending.read_text()).get("hit_count") if pending.exists() else None
    if pending.exists():
        pending.unlink()
    return r.returncode, _norm(r.stdout, home), hits


def loop_arm(home, sid, src=SRC, env=None):
    transcript = _transcript(home, 10)
    state = home / ARM_STATE
    if state.exists():
        state.unlink()
    r = _run(_hook(src, "engram-loop-arm-stop-hook.py"), home,
             _payload(sid, transcript_path=transcript), env=env)
    return r.returncode, _norm(r.stdout, home), state.exists()


def _compact_home(home):
    (home / "session_log.md").write_text(f"## Nap: {CHECKPOINT}\n")
    (home / "warm-briefing.md").write_text("## From this session\n\nthe arc\n")


def compact(home, sid, src=SRC, wake=False, env=None):
    """-> (exit code, stderr, context, the request's `loop`)."""
    _compact_home(home)
    args = ["--session", "" if sid is None else sid, "--backup-ok", "true", "--checkpoint-at", CHECKPOINT]
    if wake:
        args += ["--wake-armed-at", "10:00Z", "--wake-for", "10:30Z"]
    out = home / "compact"
    shutil.rmtree(out, ignore_errors=True)
    r = _run(src / "tools" / "compact-request.py", home, args=args, env=env)
    context, loop = "", None
    if (out / "request.json").exists():
        context = (out / "context.md").read_text()
        loop = json.loads((out / "request.json").read_text())["loop"]
    context = context.replace(f"session {sid or ''})", "session <S>)")
    return r.returncode, _norm(r.stderr, home), _norm(context, home), loop


READERS = {"banner-hook": banner_hook, "banner-surface": banner_surface, "deference": deference,
           "loop-arm": loop_arm, "compact": compact}


# --- 1: the four answers, each reader as the real hook or tool -------------------------------

@pytest.mark.parametrize("reader,sid", [(r, ME) for r in READERS] + [(r, None) for r in READERS if r != "compact"])
@pytest.mark.parametrize("owner", ["", ME, "unknown-owner-none", 7], ids=["empty", "mine", "unowned", "number"])
def test_a_marker_that_is_not_anothers_is_honoured(tmp_path, reader, owner, sid):
    if owner == "unknown-owner-none":
        owner = None
    want = READERS[reader](_home(tmp_path, ABSENT, "plain"), sid)
    got = READERS[reader](_home(tmp_path, owner, "owned"), sid)
    assert got == want


@pytest.mark.parametrize("reader", [r for r in READERS if r != "compact"])
def test_anothers_marker_reads_as_no_marker(tmp_path, reader):
    none = READERS[reader](_home(tmp_path, NO_MARKER, "none"), ME)
    plain = READERS[reader](_home(tmp_path, ABSENT, "plain"), ME)
    other = READERS[reader](_home(tmp_path, THEM, "other"), ME)
    assert other == none
    assert plain != none, "the case does not show that the marker changes anything"


@pytest.mark.parametrize("owner", [ME + "-x", ME[:-2]], ids=["owner-is-longer", "owner-is-shorter"])
@pytest.mark.parametrize("reader", list(READERS))
def test_an_owner_id_that_only_begins_alike_is_anothers(tmp_path, reader, owner):
    """Only the whole id counts.  The session keeps its full id in both cases: in the second one the
    session's id is the owner plus a tail."""
    plain = READERS[reader](_home(tmp_path, ABSENT, "plain"), ME)
    near = READERS[reader](_home(tmp_path, owner, "near"), ME)
    other = READERS[reader](_home(tmp_path, THEM, "other"), ME)
    assert near == other
    assert plain != other, "the case does not show that the marker changes anything"


def test_anothers_marker_is_no_wake(tmp_path):
    home = _home(tmp_path, THEM)
    code, err, context, loop = compact(home, ME)
    assert code == 3 and context == "" and not (home / "compact" / "request.json").exists()
    assert "another session" in err, err


NOT_FULL_IDS = {"shortened": ME[:8], "upper-case": ME.upper(), "placeholder": "<your session id>",
                "spaces": f"  {ME}  ", "last-one-missing": ME[:-1],
                "text-after-it": f"{ME}-x", "empty": "", "newline": ME + "\n",
                "36-characters": "a" * 36, "not-hex": "z" + ME[1:], "no-dashes": ME.replace("-", ""),
                "groups-moved": "0a1b2c3-d4e5f-4a6b-8c7d-9e0f1a2b3c4d"}


@pytest.mark.parametrize("wake", [False, True], ids=["no-flags", "flags"])
@pytest.mark.parametrize("owner", [ABSENT, ME, THEM, NO_MARKER], ids=["unowned", "mine", "anothers", "no-marker"])
@pytest.mark.parametrize("typed", list(NOT_FULL_IDS.values()), ids=list(NOT_FULL_IDS))
def test_a_typed_id_that_is_not_a_full_one_is_refused(tmp_path, typed, owner, wake):
    """``--session`` is typed by hand.  A request with such an id is never used, and once written it
    would keep the nap backstop hook from asking with the real id."""
    home = _home(tmp_path, owner)
    code, err, context, _ = compact(home, typed, wake=wake)
    assert code == 3 and "not a full session id" in err, err
    assert len(err.strip().splitlines()) == 1 and len(err.strip()) <= 250, err
    assert context == "" and not (home / "compact").exists()


def test_the_id_is_checked_after_the_old_request_is_gone_and_before_the_rest(tmp_path):
    home = _home(tmp_path, NO_MARKER)
    (home / "warm-briefing.md").write_text("no session section\n")
    out = home / "compact"
    out.mkdir()
    (out / "request.json").write_text(json.dumps({"session_id": ME}))
    r = _run(SRC / "tools" / "compact-request.py", home, args=["--session", ME[:8], "--backup-ok", "false"])
    assert r.returncode == 3 and "not a full session id" in r.stderr, r.stderr
    assert not (out / "request.json").exists()


def test_the_id_is_the_typed_one_and_not_the_one_in_the_environment(tmp_path):
    home = _home(tmp_path, ME)
    code, err, _, _ = compact(home, ME, env=_env(home, CLAUDE_CODE_SESSION_ID=THEM))
    assert code == 0, err
    assert json.loads((home / "compact" / "request.json").read_text())["session_id"] == ME
    code, err, _, _ = compact(home, ME[:8], env=_env(home, CLAUDE_CODE_SESSION_ID=ME))
    assert code == 3 and "not a full session id" in err, err


def test_a_full_id_of_another_version_is_compared_too(tmp_path):
    """Ids that begin with the time (version 7) have the same form."""
    mine, theirs = "019b5c3d-4e5f-7a6b-9c7d-9e0f1a2b3c4d", "019b5c3d-4e5f-7a6b-9c7d-9e0f1a2b3c4e"
    home = _home(tmp_path, theirs)
    code, err, _, _ = compact(home, mine)
    assert code == 3 and "another session" in err, err
    code, _, context, loop = compact(home, theirs)
    assert code == 0 and loop is True and "loop marker: present" in context


def test_with_wake_flags_the_context_says_no_loop_and_carries_no_text(tmp_path):
    home = _home(tmp_path, THEM)
    code, _, context, loop = compact(home, ME, wake=True)
    assert code == 0 and loop is False
    assert "this session has no loop" in context and THEM in context and OLD_STAMP[:4] in _raw_context(home)
    assert OLD_STAMP in _raw_context(home)
    assert "a one-shot wake was armed at 10:00Z for 10:30Z" in context
    for path in (home / "compact").iterdir():
        text = path.read_text()
        assert not [word for word in SECRETS if word in text], path


def _raw_context(home):
    return (home / "compact" / "context.md").read_text()


# --- 2: a session with no id is never "other" ------------------------------------------------

@pytest.mark.parametrize("env_id", [None, THEM, ME], ids=["env-none", "env-another", "env-owner"])
@pytest.mark.parametrize("owner", [THEM, "unknown"])
@pytest.mark.parametrize("reader", [r for r in READERS if r != "compact"])
def test_a_payload_without_an_id_keeps_the_marker(tmp_path, reader, owner, env_id):
    def env(home):
        return _env(home, **({} if env_id is None else {"CLAUDE_CODE_SESSION_ID": env_id}))

    plain = _home(tmp_path, ABSENT, "plain")
    owned = _home(tmp_path, owner, "owned")
    assert READERS[reader](owned, None, env=env(owned)) == READERS[reader](plain, None, env=env(plain))


@pytest.mark.parametrize("sid", ["", 7, None])
def test_the_arm_reminder_still_comes_without_a_usable_id(tmp_path, sid):
    home = _home(tmp_path, THEM)
    r = _run(_hook(SRC, "engram-loop-arm-stop-hook.py"), home,
             {"session_id": sid, "transcript_path": _transcript(home, 10)})
    assert json.loads(r.stdout)["decision"] == "block", r.stdout


# --- 3: the banner through the real surface hook, and every band -----------------------------

def test_the_surface_hook_passes_the_id_to_the_banner(tmp_path):
    other = banner_surface(_home(tmp_path, THEM, "other"), ME)[1]
    mine = banner_surface(_home(tmp_path, ME, "mine"), ME)[1]
    assert "loop mode" in mine and "loop mode" not in other


@pytest.mark.parametrize("tokens", [99_000, 87_000, 50_000, 10_000])
def test_every_band_of_anothers_banner_is_the_ordinary_one(tmp_path, tokens):
    none = banner_hook(_home(tmp_path, NO_MARKER, "none"), ME, tokens=tokens)
    other = banner_hook(_home(tmp_path, THEM, "other"), ME, tokens=tokens)
    assert other == none and other[1].startswith("[Drowsiness")


# --- what the early returns skip --------------------------------------------------------------

@pytest.mark.parametrize("message", ["Done.", "Should I proceed?"])
def test_anothers_turn_leaves_the_pending_deference_marker(tmp_path, message):
    """Neither the own note (#5441) nor the old file: the Stop hook is out before it looks at them."""
    home = _home(tmp_path, THEM)
    own = home / "state" / "minds" / ME / "main" / "deference-detected.json"
    own.parent.mkdir(parents=True)
    old = home / "deference-detected.json"
    for path in (own, old):
        path.write_text('{"pending": true, "hits": [{"label": "x", "snippet": "of an earlier reply"}]}')
    before = own.read_bytes(), old.read_bytes()
    r = _run(_hook(SRC, "engram-deference-detector-stop.py"), home,
             _payload(ME, last_assistant_message=message, transcript_path=_transcript(home, 10)))
    assert r.returncode == 0 and (own.read_bytes(), old.read_bytes()) == before


def test_anothers_stop_leaves_the_loop_state_files(tmp_path):
    home = _home(tmp_path, THEM)
    for name in (ARM_STATE, QUIET_STATE):
        (home / name).write_text('{"of": "the loop session"}')
    r = _run(_hook(SRC, "engram-loop-arm-stop-hook.py"), home,
             _payload(ME, transcript_path=_transcript(home, 10)))
    assert r.returncode == 0 and r.stdout == ""
    for name in (ARM_STATE, QUIET_STATE):
        assert (home / name).read_text() == '{"of": "the loop session"}', name


def test_anothers_marker_is_silent_on_managed_codex_too(tmp_path):
    def run(owner, name):
        home = _home(tmp_path, owner, name)
        return loop_arm(home, ME, env=_env(home, CODEX_PLUGIN_ROOT="/nowhere"))

    plain, other = run(ABSENT, "plain"), run(THEM, "other")
    assert json.loads(plain[1])["decision"] == "block" and "Codex" in plain[1], plain
    assert other == (0, "", False)


# --- 6: the seat questions and the prompt detector do not ask who owns it ---------------------

def _status(home, src=SRC):
    code = ("import json, sys\n"
            f"sys.path.insert(0, {str(src / 'tools')!r})\n"
            "import _status_derive\n"
            "print(json.dumps(_status_derive._read_loop_mode()))\n")
    # the id of a session is known to the process, so that an owner check here would show
    r = subprocess.run([sys.executable, "-c", code], env=_env(home, CLAUDE_CODE_SESSION_ID=ME),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    if data is not None:
        data.pop("owner_session", None)
    return data


def _prompt_detector(home, src=SRC, prompt="zzPROMPTzz"):
    cooldown = home / "deference-cooldown-at.txt"
    r = _run(_hook(src, "engram-deference-detector-prompt.py"), home, _payload(ME, prompt=prompt))
    wrote = cooldown.exists()
    if wrote:
        cooldown.unlink()
    return r.returncode, _norm(r.stdout, home), wrote


@pytest.mark.parametrize("owner", [ME, THEM])
@pytest.mark.parametrize("reader", [_status, _prompt_detector], ids=["status", "prompt-detector"])
def test_no_owner_check_where_the_question_is_not_whose(tmp_path, reader, owner):
    assert reader(_home(tmp_path, owner, "owned")) == reader(_home(tmp_path, ABSENT, "plain"))


# --- 7: the two lines --------------------------------------------------------------------------

def line_start(home, sid, source="startup", src=SRC, env=None):
    r = _run(_hook(src, "engram-loop-owner-start-hook.py"), home,
             _payload(sid, source=source, hook_event_name="SessionStart"), env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _loop_prompt(core="wake and look"):
    code = (f"import sys; sys.path.insert(0, {str(SRC / 'tools')!r})\n"
            f"from loop_prompt import format_loop_prompt; print(format_loop_prompt({core!r}, kind='heartbeat'), end='')")
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                          check=True).stdout


def line_wake(home, sid, prompt=None, src=SRC, env=None):
    r = _run(_hook(src, "engram-surface-hook.py"), home,
             _payload(sid, prompt=_loop_prompt() if prompt is None else prompt), env=env)
    assert r.returncode == 0, r.stderr
    return _context(r.stdout)


def _the_line(text):
    lines = [ln for ln in text.splitlines() if "claim --reason" in ln]
    assert len(lines) == 1, text
    return lines[0]


def _check_line(line, owner_shown=THEM):
    assert owner_shown in line and OLD_STAMP in line and "not in that loop" in line, line
    assert not [word for word in SECRETS if word in line], line


@pytest.mark.parametrize("source", ["startup", "clear", "fork", "resume", "compact"])
def test_the_start_line_for_another_session(tmp_path, source):
    out = line_start(_home(tmp_path, THEM), ME, source)
    _check_line(_the_line(json.loads(out)["hookSpecificOutput"]["additionalContext"]))


@pytest.mark.parametrize("owner,sid", [(ME, ME), (ABSENT, ME), ("", ME), (THEM, None), (THEM, ""),
                                       (NO_MARKER, ME)])
def test_no_start_line_unless_another_session(tmp_path, owner, sid):
    assert line_start(_home(tmp_path, owner), sid, "compact") == ""


@pytest.mark.parametrize("escape", [False, True], ids=["plain", "html-escaped"])
def test_the_line_on_a_loop_wake(tmp_path, escape):
    prompt = _loop_prompt()
    assert prompt.rstrip().endswith(EMPTY_MARKER)
    if escape:
        prompt = html.escape(prompt)
    _check_line(_the_line(line_wake(_home(tmp_path, THEM), ME, prompt)))


@pytest.mark.parametrize("owner,sid,prompt", [
    (THEM, ME, "an ordinary prompt " + EMPTY_MARKER), (ME, ME, None), (ABSENT, ME, None),
    (THEM, None, None), (NO_MARKER, ME, None),
])
def test_no_wake_line_otherwise(tmp_path, owner, sid, prompt):
    assert "claim --reason" not in line_wake(_home(tmp_path, owner), sid, prompt)


@pytest.mark.parametrize("line", [line_start, line_wake], ids=["start", "wake"])
def test_a_hostile_owner_id_is_cut_and_cleaned(tmp_path, line):
    owner = "a\nb\x1b‮" + "c" * 200
    out = line(_home(tmp_path, owner), ME)
    if line is line_start:
        out = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    text = _the_line(out)
    assert "a?b??" + "c" * 75 in text and "c" * 76 not in text, text


def test_a_hostile_owner_id_is_cut_and_cleaned_in_the_compact_context(tmp_path):
    context = compact(_home(tmp_path, "a\nb\x1b\u202e" + "c" * 200), ME, wake=True)[2]
    assert "(owner a?b??" + "c" * 75 + ", last written" in context, context


# --- 8: what else can be at the path -----------------------------------------------------------

def _put(home, kind):
    marker = home / "loop-mode.json"
    if kind == "fifo":
        os.mkfifo(marker)
    elif kind == "directory":
        marker.mkdir()
    elif kind == "broken":
        marker.write_text("{not json")
    elif kind == "list":
        marker.write_text("[1]")
    elif kind == "dangling":
        marker.symlink_to(home / "nothing-there")
    else:
        target = home.parent / "target.json"
        target.write_text(json.dumps(_marker(THEM)))
        if kind == "link":
            marker.symlink_to(target)
        else:
            os.link(target, marker)


@pytest.mark.parametrize("kind", ["fifo", "directory", "broken", "list", "link", "hardlink"])
def test_an_unusable_marker_is_never_anothers(tmp_path, kind):
    """Presence only: banner and deference honour it; the lines say nothing; nothing hangs."""
    home = _home(tmp_path, NO_MARKER, "odd")
    _put(home, kind)
    plain = _home(tmp_path, ABSENT, "plain")
    assert banner_hook(home, ME) == banner_hook(plain, ME)
    assert banner_surface(home, ME) == banner_surface(plain, ME)
    assert deference(home, ME) == deference(plain, ME)
    assert line_start(home, ME) == ""
    assert "claim --reason" not in line_wake(home, ME)


@pytest.mark.parametrize("kind", ["fifo", "directory", "broken", "list", "link", "hardlink"])
def test_arm_and_compact_and_rearm_and_status_on_an_unusable_marker(tmp_path, kind):
    home = _home(tmp_path, NO_MARKER, "odd")
    _put(home, kind)
    # the arm hook cannot tell the pacer: silent, exit 0, no state file (also on a JSON list)
    assert loop_arm(home, ME) == (0, "", False)
    code, _, context, loop = compact(home, ME)
    assert code == 0 and loop is True and "loop marker: unreadable" in context
    assert not [word for word in SECRETS if word in context]
    r = _run(SRC / "tools" / "loop_prompt.py", home, args=("--rearm-delay",))
    assert r.returncode == 2 and r.stderr.startswith("loop_prompt: ") and r.stderr.count("\n") == 1, r.stderr
    assert _status(home) is None
    # the stored prompt cannot be read, so the text counts as a person's
    assert _prompt_detector(home)[2] is True


@pytest.mark.parametrize("stored,typed", [("zzPROMPTzz", True), ("<loop-wake>\nzzPROMPTzz", False)],
                         ids=["no-machine-mark", "loop-wake"])
def test_behind_a_link_only_the_marks_of_a_machine_prompt_count(tmp_path, stored, typed):
    """The stored prompt is not read through a link; a prompt is still machine text by its own marks."""
    home = _home(tmp_path, NO_MARKER)
    target = tmp_path / "target.json"
    target.write_text(json.dumps(_marker(loop_prompt=stored)))
    (home / "loop-mode.json").symlink_to(target)
    assert _prompt_detector(home, prompt=stored)[2] is typed
    plain = _home(tmp_path, NO_MARKER, "plain")
    (plain / "loop-mode.json").write_text(target.read_text())
    assert _prompt_detector(plain, prompt=stored)[2] is False


def test_the_wake_line_is_in_the_head(tmp_path):
    """The head is the part the final cut keeps first."""
    home = _home(tmp_path, THEM)
    script = _hook(SRC, "engram-surface-hook.py")
    code = ("import json, runpy, sys\n"
            f"sys.path.insert(0, {str(script.parent)!r})\n"
            "import _hooklib\n"
            "real = _hooklib.emit_context\n"
            "def spy(head, body, **k):\n"
            "    sys.stderr.write('HEAD=' + json.dumps(head) + '\\n')\n"
            "    return real(head, body, **k)\n"
            "_hooklib.emit_context = spy\n"
            f"runpy.run_path({str(script)!r}, run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-c", code], env=_env(home), capture_output=True, text=True, timeout=30,
                       input=json.dumps(_payload(ME, prompt=_loop_prompt())), cwd=str(home.parent))
    heads = [json.loads(ln[5:]) for ln in r.stderr.splitlines() if ln.startswith("HEAD=")]
    assert len(heads) == 1 and "claim --reason" in heads[0], r.stderr


def test_the_command_in_the_line_takes_the_marker_over(tmp_path):
    home = _home(tmp_path, THEM)
    line = _the_line(json.loads(line_start(home, ME))["hookSpecificOutput"]["additionalContext"])
    command = line[line.index("python3 "):line.rindex("]")].replace("--reason TEXT", "--reason mine-now")
    command = command.replace("python3", shlex.quote(sys.executable), 1)
    r = subprocess.run(["bash", "-c", command], env=_env(home, CLAUDE_CODE_SESSION_ID=ME), capture_output=True,
                       text=True, timeout=30, cwd=str(home.parent))
    assert r.returncode == 0, r.stderr
    assert line_start(home, ME) == "" and loop_arm(home, ME)[1]


def test_the_line_in_the_plugin_layout_and_a_path_with_a_space(tmp_path):
    """In a built plugin the hooks sit directly in hooks/, not in hooks/claude/."""
    root = tmp_path / "a plugin"
    shutil.copytree(SRC, root, ignore=shutil.ignore_patterns("__pycache__", "skills", "viz", "forum", "hooks"))
    shutil.copytree(SRC / "hooks" / "claude", root / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    home = _home(tmp_path, THEM)
    r = _run(root / "hooks" / "engram-loop-owner-start-hook.py", home, _payload(ME, source="startup"))
    line = _the_line(json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
    words = shlex.split(line[line.index("python3 "):line.rindex("]")])
    assert words == ["python3", str(root / "tools" / "loop_marker_set.py"), "claim", "--reason", "TEXT"]


def test_a_dangling_link_reads_as_no_marker(tmp_path):
    home = _home(tmp_path, NO_MARKER, "odd")
    _put(home, "dangling")
    none = _home(tmp_path, NO_MARKER, "none")
    for reader in READERS.values():
        assert reader(home, ME) == reader(none, ME)
    assert line_start(home, ME) == "" and "claim --reason" not in line_wake(home, ME)


@pytest.mark.parametrize("function,want", [("_marker_has_loop_prompt", False),
                                           ("_pacer_is_schedule_wakeup", False), ("_read_waiting_on", None)])
def test_each_read_of_the_arm_hook_refuses_a_link(tmp_path, function, want):
    home = _home(tmp_path, NO_MARKER)
    target = tmp_path / "target.json"
    target.write_text(json.dumps(_marker(waiting_on={"description": "d", "return_by": "2999-01-01T00:00:00Z"})))
    (home / "loop-mode.json").symlink_to(target)
    code = ("import importlib.util, sys\n"
            f"s = importlib.util.spec_from_file_location('h', {str(_hook(SRC, 'engram-loop-arm-stop-hook.py'))!r})\n"
            "h = importlib.util.module_from_spec(s); s.loader.exec_module(h)\n"
            f"print(repr(h.{function}(h.LOOP_MARKER_PATH)), repr(h.{function}({str(target)!r})))\n")
    r = subprocess.run([sys.executable, "-c", code], env=_env(home), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    linked, direct = r.stdout.split(" ", 1)
    assert linked == repr(want) and direct.strip() != repr(want), r.stdout


def _replace_between_open_and_check(home, script, owner, payload):
    """Run ``script`` while another writer replaces the marker right after the first open of it."""
    marker = home / "loop-mode.json"
    fresh = home / "fresh.json"
    fresh.write_text(json.dumps(_marker(owner)))
    os.utime(fresh, (OLD, OLD))
    code = ("import os, runpy, sys\n"
            f"m, fresh, done = {str(marker)!r}, {str(fresh)!r}, []\n"
            "real = os.open\n"
            "def opened(p, *a, **k):\n"
            "    fd = real(p, *a, **k)\n"
            "    if p == m and not done:\n"
            "        done.append(1); os.replace(fresh, m)\n"
            "    return fd\n"
            "os.open = opened\n"
            "sys.argv = sys.argv[1:]\n"
            f"sys.path.insert(0, {str(Path(script).parent)!r})\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-c", code, str(script)], env=_env(home), input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30, cwd=str(home.parent))
    assert not fresh.exists(), "the replacement did not happen"
    return r


@pytest.mark.parametrize("owner", [ME, THEM], ids=["mine", "other"])
def test_a_marker_replaced_while_it_is_opened_is_looked_at_again(tmp_path, owner):
    home = _home(tmp_path, owner)
    r = _replace_between_open_and_check(home, _hook(SRC, "engram-loop-arm-stop-hook.py"), owner,
                                        _payload(ME, transcript_path=_transcript(home, 10)))
    assert bool(r.stdout) is (owner == ME), (r.stdout, r.stderr)


def test_owner_and_time_in_a_line_come_from_one_file(tmp_path):
    """The path is replaced after the look and before the open: the line shows the opened file."""
    home = _home(tmp_path, "session-old-2222")
    marker, fresh = home / "loop-mode.json", home / "fresh.json"
    fresh.write_text(json.dumps(_marker(THEM)))
    os.utime(fresh, (OLD, OLD))
    os.utime(marker, (OLD - 86_400, OLD - 86_400))
    script = _hook(SRC, "engram-loop-owner-start-hook.py")
    code = ("import os, runpy, sys\n"
            f"m, fresh = {str(marker)!r}, {str(fresh)!r}\n"
            "real = os.lstat\n"
            "def lstat(p, *a, **k):\n"
            "    st = real(p, *a, **k)\n"
            "    if os.fspath(p) == m and os.path.exists(fresh):\n"
            "        os.replace(fresh, m)\n"
            "    return st\n"
            "os.lstat = lstat\n"
            f"sys.path.insert(0, {str(script.parent)!r})\n"
            f"runpy.run_path({str(script)!r}, run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-c", code], env=_env(home), input=json.dumps(_payload(ME)),
                       capture_output=True, text=True, timeout=30, cwd=str(home.parent))
    assert not fresh.exists()
    _check_line(_the_line(json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]))


# --- 9: the shared module missing or failing ---------------------------------------------------

def _tree(tmp_path):
    """A copy of the source to break.  Under src/engram, or the hooks do not find the shared module
    even when it is sound, and a case about a broken one says nothing."""
    src = tmp_path / "tree" / "src" / "engram"
    shutil.copytree(SRC, src, ignore=shutil.ignore_patterns("__pycache__", "skills", "viz", "forum"))
    return src


def _check_honoured(name, reader, got, tmp_path, src):
    """``got`` shows the loop: a reader that drops every marker under the fault must not pass."""
    assert got != reader(_home(tmp_path, NO_MARKER, f"{name}-none"), ME, src=src), name
    if name == "compact":
        assert got[0] == 0 and got[3] is True, got


def test_the_sound_copy_finds_the_shared_module(tmp_path):
    src = _tree(tmp_path)
    for name, reader in READERS.items():
        plain = reader(_home(tmp_path, ABSENT, f"{name}-plain"), ME, src=src)
        other = reader(_home(tmp_path, THEM, f"{name}-other"), ME, src=src)
        assert other != plain, name
    _check_line(_the_line(line_wake(_home(tmp_path, THEM, "wake"), ME, src=src)))
    assert "claim --reason" in line_start(_home(tmp_path, THEM, "start"), ME, src=src)


@pytest.mark.parametrize("fault", ["missing", "raising"])
def test_without_the_shared_module_every_reader_is_as_before(tmp_path, fault):
    src = _tree(tmp_path)
    module = src / "engram_loop_marker.py"
    if fault == "missing":
        module.unlink(missing_ok=True)
    else:
        module.write_text("raise RuntimeError('broken')\n")
    for name, reader in READERS.items():
        plain = reader(_home(tmp_path, ABSENT, f"{name}-plain"), ME, src=src)
        other = reader(_home(tmp_path, THEM, f"{name}-other"), ME, src=src)
        assert other == plain, name
        _check_honoured(name, reader, plain, tmp_path, src)
    assert line_start(_home(tmp_path, THEM, "start"), ME, src=src) == ""
    # the readers with no owner check read as before too: the earlier read follows a link
    linked = _home(tmp_path, NO_MARKER, "linked")
    _put(linked, "link")
    assert _status(linked, src=src)["topic"] == "zzTOPICzz"
    assert _prompt_detector(linked, src=src)[2] is False
    assert _run(src / "tools" / "loop_prompt.py", linked, args=("--rearm-delay",)).returncode == 0
    assert loop_arm(linked, ME, src=src)[1]
    assert "claim --reason" not in line_wake(_home(tmp_path, THEM, "wake"), ME, src=src)


def test_a_read_that_fails_inside_the_shared_module_honours_the_marker(tmp_path):
    """The module loads, but its read raises: a session is not told that the loop is another's."""
    src = _tree(tmp_path)
    module = src / "engram_loop_marker.py"
    text = module.read_text(encoding="utf-8")
    assert text.count("        path = self.path\n") == 1
    module.write_text(text.replace("        path = self.path\n", "        raise RuntimeError('broken')\n"),
                      encoding="utf-8")
    for name, reader in READERS.items():
        plain = reader(_home(tmp_path, ABSENT, f"{name}-plain"), ME, src=src)
        other = reader(_home(tmp_path, THEM, f"{name}-other"), ME, src=src)
        assert other == plain, name
        _check_honoured(name, reader, plain, tmp_path, src)
    assert line_start(_home(tmp_path, THEM, "start"), ME, src=src) == ""
    assert "claim --reason" not in line_wake(_home(tmp_path, THEM, "wake"), ME, src=src)


@pytest.mark.parametrize("fault", ["missing", "raising"])
@pytest.mark.parametrize("args", [("show",), ("start",), ("remove",), ("--string", "state", "x")],
                         ids=["show", "start", "remove", "set"])
def test_the_tool_refuses_without_the_shared_module(tmp_path, args, fault):
    src = _tree(tmp_path)
    module = src / "engram_loop_marker.py"
    if fault == "missing":
        module.unlink()
    else:
        module.write_text("raise RuntimeError('broken')\n")
    home = _home(tmp_path, ME)
    before = sorted(os.listdir(home)), (home / "loop-mode.json").read_bytes()
    r = _run(src / "tools" / "loop_marker_set.py", home, payload={}, args=args)
    assert r.returncode == 1 and r.stdout == "" and r.stderr.count("\n") == 1, (r.stdout, r.stderr)
    assert r.stderr.startswith("loop_marker_set: cannot load engram_loop_marker"), r.stderr
    assert (sorted(os.listdir(home)), (home / "loop-mode.json").read_bytes()) == before


def test_a_json_list_marker_is_silent_in_the_arm_hook_also_without_the_shared_module(tmp_path):
    """The earlier read is the fallback, and it can hand the pacer check a list."""
    src = _tree(tmp_path)
    (src / "engram_loop_marker.py").unlink()
    home = _home(tmp_path, NO_MARKER)
    _put(home, "list")
    r = _run(_hook(src, "engram-loop-arm-stop-hook.py"), home, _payload(ME, transcript_path=_transcript(home, 10)))
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r.stderr
    assert not (home / ARM_STATE).exists()


@pytest.mark.parametrize("text", ["[1]", '"x"', "7", "null"], ids=["list", "string", "number", "null"])
def test_the_prompt_detector_reads_no_object_as_unreadable_also_without_the_shared_module(tmp_path, text):
    """The earlier read is the fallback, and it can hand the prompt comparison something with no .get."""
    def run(src, name):
        home = _home(tmp_path, NO_MARKER, name)
        (home / "loop-mode.json").write_text(text)
        r = _run(_hook(src, "engram-deference-detector-prompt.py"), home, _payload(ME, prompt="zzPROMPTzz"))
        return r.returncode, r.stdout, r.stderr, (home / "deference-cooldown-at.txt").exists()

    src = _tree(tmp_path)
    (src / "engram_loop_marker.py").unlink()
    want = run(SRC, "with-module")
    assert want == (0, "", "", True), want
    assert run(src, "without-module") == want


# --- a test that was missing for merged code ----------------------------------------------------

def test_the_strict_read_takes_the_time_of_the_opened_file(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SRC))
    import engram_regular_io as rio

    path, fresh = tmp_path / "m", tmp_path / "fresh"
    path.write_bytes(b"old")
    os.utime(path, (OLD, OLD))
    fresh.write_bytes(b"new")
    real = rio._open_single_regular

    def then_replace(*a, **k):
        fd = real(*a, **k)
        os.replace(fresh, path)
        return fd

    monkeypatch.setattr(rio, "_open_single_regular", then_replace)
    data, st = rio.read_regular_bytes_strict(path)
    assert (data, st.st_mtime) == (b"old", OLD)


# --- the hook entry -----------------------------------------------------------------------------

def test_the_start_line_has_its_own_hook_entry():
    hooks = json.loads((SRC / "hooks" / "hooks.json").read_text())["hooks"]["SessionStart"]
    entries = [h for group in hooks for h in group["hooks"]
               if "engram-loop-owner-start-hook.py" in h["command"]]
    assert len(entries) == 1 and entries[0]["timeout"] == 3
