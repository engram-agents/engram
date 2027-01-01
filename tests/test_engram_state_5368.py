"""The state list and the state module (engram 5368, PR 1a).

The contract cells (C1 to C11), the security cells (S1 to S6, without the two S6 rows
that belong to the guard PR), the cleanup cells (S4, S5)
and the README cell. Every test works in a temporary data directory.
"""

import ast
import builtins
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import engram_config_io
import engram_state
from engram_state import (
    SEAT,
    Mind,
    NotMoved,
    NoValue,
    StateNotWritten,
    StateStore,
    UndeclaredState,
    WrongScope,
)

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "engram"
MODULE = SRC / "engram_state.py"
LIST = SRC / "engram_state_list.py"
README = REPO / "docs" / "ENGRAM_STATE.md"

MARKER = "MARKERWORD"


def _entry(name, scope="mind", shape="json", **kw):
    e = {"name": name, "scope": scope, "about": "a test state", "writers": ["test"],
         "shape": shape, "where": "state/", "grows": "fixed", "sensitive": True}
    e.update(kw)
    return e


STATES = [
    _entry("recall", max_bytes=200, on_compact="clear"),
    _entry("shown", shape="rows", max_bytes=400, on_compact="clear"),
    _entry("third", on_compact="clear"),
    _entry("counter"),
    _entry("strict", on_corrupt="refuse"),
    _entry("strict-rows", shape="rows", on_corrupt="refuse"),
    _entry("pins", starts_from="seat-pins"),
    _entry("rebuilt", rebuild="from_test"),
    _entry("seat-pins", scope="seat"),
    _entry("seat-log", scope="seat", shape="rows"),
    _entry("old-file", scope="seat", where="old-file.json"),
    _entry("old-mind", where="old-mind.json"),
]
REBUILDERS = {"from_test": lambda store, mind: {"n": 42}}

M = Mind("s1")
H = Mind("s1", "a1")


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    return d


@pytest.fixture
def store(data):
    return StateStore(data, states=STATES, rebuilders=REBUILDERS)


def mdir(data, sid="s1", mind="main"):
    return data / "state" / "minds" / sid / mind


def listing(root):
    """Every path below root with its kind and bytes."""
    out = {}
    for base, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(base, n)
            rel = os.path.relpath(p, root)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(p))
            elif stat.S_ISREG(st.st_mode):
                try:
                    out[rel] = ("file", Path(p).read_bytes(), st.st_ino)
                except PermissionError:
                    out[rel] = ("file-unreadable", st.st_size, st.st_ino)
            else:
                out[rel] = ("other", stat.S_IFMT(st.st_mode), st.st_ino)
    return out


def child(code, *args, **kw):
    env = dict(os.environ, PYTHONPATH=str(SRC))
    return subprocess.Popen([sys.executable, "-c", code, *map(str, args)], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **kw)


HOLD = """
import fcntl, os, sys
fds = []
for p in sys.argv[1:]:
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a lock leaked by a test fails here at once
    fds.append(fd)
print("held", flush=True)
sys.stdin.read()
"""


class Holder:
    """Another process that holds the lock files until the block ends."""

    def __init__(self, *paths):
        for p in paths:
            Path(p).parent.mkdir(parents=True, exist_ok=True)
        self.paths = paths

    def __enter__(self):
        self.proc = child(HOLD, *self.paths)
        assert self.proc.stdout.readline().strip() == "held"
        return self.proc

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.wait()


def stderr_lines(capsys):
    return [line for line in capsys.readouterr().err.splitlines() if line]


# ---------------------------------------------------------------- the list

ENTRY_REQUIRED = {"name", "scope", "about", "writers", "shape", "where", "grows", "sensitive"}
ENTRY_OPTIONAL = {"max_bytes", "on_compact", "starts_from", "on_corrupt", "rebuild", "why", "lost", "when_missing",
                  "without_record"}


def check_list(states, rebuilders):
    """The list check: returns the problems, empty when the list is well formed."""
    import re
    bad = []
    names = [e.get("name") for e in states]
    for n in names:
        if names.count(n) != 1:
            bad.append("%s: not unique" % n)
    by_name = {e.get("name"): e for e in states}
    for e in states:
        n = e.get("name")
        if set(e) - ENTRY_REQUIRED - ENTRY_OPTIONAL:
            bad.append("%s: unknown field" % n)
        if ENTRY_REQUIRED - set(e):
            bad.append("%s: missing field" % n)
            continue
        if not (isinstance(n, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", n)) or n == "unknown":
            bad.append("%s: bad name" % n)
        if e["scope"] not in ("seat", "mind"):
            bad.append("%s: scope" % n)
        if e["shape"] not in ("json", "rows"):
            bad.append("%s: shape" % n)
        if e.get("on_compact", "keep") not in ("keep", "clear"):
            bad.append("%s: on_compact" % n)
        if e.get("on_corrupt", "refuse") not in ("set_aside", "refuse"):
            bad.append("%s: on_corrupt" % n)
        if e["grows"] not in ("fixed", "trimmed", "can grow"):
            bad.append("%s: grows" % n)
        if type(e["sensitive"]) is not bool:
            bad.append("%s: sensitive" % n)
        if e["scope"] == "mind" and e["sensitive"] is False and not e.get("why"):
            bad.append("%s: sensitive false needs why" % n)
        if e["scope"] != "mind" and ("starts_from" in e or "on_compact" in e):
            bad.append("%s: mind-only field on seat state" % n)
        if "starts_from" in e and by_name.get(e["starts_from"], {}).get("scope") != "seat":
            bad.append("%s: starts_from is not a seat state" % n)
        if "rebuild" in e and e["rebuild"] not in rebuilders:
            bad.append("%s: rebuild names no function" % n)
        if "rebuild" in e and e["shape"] == "rows":
            bad.append("%s: rebuild on rows (append never calls it)" % n)
        if not (isinstance(e.get("max_bytes", 1), int) and e.get("max_bytes", 1) > 0):
            bad.append("%s: max_bytes" % n)
    return bad


def _literal_list():
    tree = ast.parse(LIST.read_text(encoding="utf-8"))
    body = tree.body
    if isinstance(body[0], ast.Expr):
        body = body[1:]
    assert len(body) == 1 and isinstance(body[0], ast.Assign), "one assignment and nothing else"
    assert [t.id for t in body[0].targets] == ["STATES"]
    return ast.literal_eval(body[0].value)


def test_list_is_literals_only():
    assert _literal_list() == engram_state.STATES


def test_real_list_is_well_formed_and_only_these_are_under_state():
    """`transcript-path`, `cleanup-seen` and `seat-stamp` are new states; the recall memory, the shown record and the
    deference note moved here and start empty."""
    states = _literal_list()
    assert check_list(states, engram_state.REBUILDERS) == []
    assert [e["name"] for e in states if e["where"] == "state/"] == [
        "transcript-path", "cleanup-seen", "seat-stamp", "in-turn-recall", "shown", "deference-detected"]
    entry = next(e for e in states if e["name"] == "in-turn-recall")
    assert (entry["scope"], entry["shape"], entry["grows"], entry["sensitive"], entry["on_compact"]) == (
        "mind", "json", "trimmed", True, "keep")
    shown = next(e for e in states if e["name"] == "shown")
    assert (shown["scope"], shown["shape"], shown["grows"], shown["sensitive"], shown["on_compact"],
            shown["max_bytes"]) == ("mind", "rows", "trimmed", True, "keep", 262144)
    assert [e["name"] for e in states if "without_record" in e] == ["in-turn-recall", "shown"]
    assert "in-turn-recall-state" not in [e["name"] for e in states]


def test_test_list_is_well_formed():
    assert check_list(STATES, REBUILDERS) == []


@pytest.mark.parametrize("bad", [
    _entry("x", extra=1), _entry("X"), _entry("x", scope="both"), _entry("x", shape="db"),
    _entry("x", sensitive=False), _entry("x", scope="seat", on_compact="clear"),
    _entry("x", rebuild="nothing"), _entry("x", grows="maybe"), _entry("x", starts_from="x"),
    _entry("x", shape="rows", rebuild="from_test"),
])
def test_list_check_refuses(bad):
    assert check_list([bad], REBUILDERS)


def test_list_check_refuses_a_repeated_name():
    assert check_list([_entry("x"), _entry("x")], REBUILDERS)


# ---------------------------------------------------------------- contract

def _four_calls(store, name, mind):
    return [
        lambda: store.read(name, mind),
        lambda: store.write(name, mind, {}, best_effort=True),
        lambda: store.update(name, mind, lambda v: v, best_effort=True),
        lambda: store.append(name, mind, {}, best_effort=True),
    ]


def test_c1_unlisted_name_raises_for_all_four_calls(store, data):
    for call in _four_calls(store, "nope", M):
        with pytest.raises(UndeclaredState):
            call()
    assert listing(data) == {}


def test_a_listed_state_at_its_old_path_raises_not_moved(store, data):
    for name, mind in (("old-file", SEAT), ("old-mind", M)):
        for call in _four_calls(store, name, mind):
            with pytest.raises(NotMoved):
                call()
    assert listing(data) == {}


def test_module_level_calls_use_the_real_list(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    with pytest.raises(NotMoved):
        engram_state.read("config")
    with pytest.raises(NotMoved):
        engram_state.write("loop-mode", M, {})
    with pytest.raises(UndeclaredState):
        engram_state.update("nope", M, lambda v: v)
    with pytest.raises(NotMoved):
        engram_state.append("recall-route-ledger", M, {})
    assert engram_state.on_compact(M) == {}
    assert os.listdir(tmp_path) == []


def test_c2_no_mind_reads_and_writes_nothing(store, data):
    store.write("recall", M, {"a": 1})
    before = listing(data)
    r = store.read("recall", None)
    assert r.status == "no_mind"
    with pytest.raises(NoValue):
        r.value
    with pytest.raises(StateNotWritten) as e:
        store.write("recall", None, {"a": 2})
    assert e.value.status == "no_mind"
    with pytest.raises(StateNotWritten):
        store.update("recall", None, lambda v: v)
    with pytest.raises(StateNotWritten):
        store.append("shown", None, {})
    assert store.write("recall", None, {}, best_effort=True) == "no_mind"
    assert listing(data) == before
    assert store.on_compact(None) == {"recall": "no_mind", "shown": "no_mind", "third": "no_mind"}
    assert listing(data) == before


def test_c3_both_directions_raise_wrong_scope(store, data):
    for call in _four_calls(store, "seat-pins", M):
        with pytest.raises(WrongScope):
            call()
    for call in _four_calls(store, "recall", SEAT):
        with pytest.raises(WrongScope):
            call()
    with pytest.raises(WrongScope):
        store.read("recall")
    with pytest.raises(WrongScope):
        store.read("seat-pins", None)
    assert listing(data) == {}


def test_c4_missing_gives_a_fresh_default_each_time(store, data):
    a = store.read("recall", M)
    assert (a.status, a.value) == ("missing", {})
    a.value["x"] = 1
    assert store.read("recall", M).value == {}
    b = store.read("shown", M)
    assert (b.status, b.value) == ("missing", [])
    b.value.append(1)
    assert store.read("shown", M).value == []
    assert listing(data) == {}, "a read of an absent state makes nothing"


def _plant_unreadable(path, kind):
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "mode000":
        path.write_text('{"keep": 1}')
        path.chmod(0)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
        (path / "inside").write_text("x")


@pytest.mark.parametrize("kind", ["mode000", "fifo", "directory"])
def test_c5a_unreadable_is_never_moved_or_overwritten(store, data, kind):
    if kind == "mode000" and os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    p = mdir(data) / "recall.json"
    _plant_unreadable(p, kind)
    before = os.lstat(p)
    content = p.stat().st_size
    start = time.monotonic()
    # The mode cell must be read before any call: a call may not chmod what it cannot open.
    r = store.read("recall", M)
    assert r.status == "unreadable"
    with pytest.raises(NoValue):
        r.value
    with pytest.raises(StateNotWritten) as e:
        store.update("recall", M, lambda v: {"new": 1})
    assert e.value.status == "unreadable"
    assert store.write("recall", M, {"new": 1}, best_effort=True) == "unreadable"
    assert time.monotonic() - start < 2
    after = os.lstat(p)
    assert (after.st_ino, stat.S_IFMT(after.st_mode), after.st_size) == (
        before.st_ino, stat.S_IFMT(before.st_mode), content)
    assert not (mdir(data) / "recall.corrupt").exists()
    if kind == "mode000":
        p.chmod(0o600)
        assert p.read_text() == '{"keep": 1}'


@pytest.mark.parametrize("name,fname,bad", [
    ("recall", "recall.json", b"{not json"),
    ("recall", "recall.json", b"[1, 2]"),
    ("recall", "recall.json", b"\xff\xfe"),
    ("shown", "shown.jsonl", b"nothing parses\nhere either\n"),
])
def test_c5b_a_read_leaves_a_corrupt_file(store, data, capsys, name, fname, bad):
    p = mdir(data) / fname
    p.parent.mkdir(parents=True)
    p.write_bytes(bad)
    r = store.read(name, M)
    assert r.status == "corrupt"
    with pytest.raises(NoValue):
        r.value
    assert p.read_bytes() == bad
    assert not (p.parent / (name + ".corrupt")).exists()
    assert len(stderr_lines(capsys)) == 1


def test_c5b_write_sets_aside_and_a_second_one_replaces_it(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_bytes(b"first bad")
    assert store.write("recall", M, {"a": 1}) == "ok"
    assert (d / "recall.corrupt").read_bytes() == b"first bad"
    assert stat.S_IMODE((d / "recall.corrupt").stat().st_mode) == 0o600
    (d / "recall.json").write_bytes(b"second bad")
    assert store.update("recall", M, lambda v: dict(v, b=2)) == "ok"
    assert (d / "recall.corrupt").read_bytes() == b"second bad"
    assert store.read("recall", M).value == {"b": 2}


def test_c5b_append_sets_aside(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "shown.jsonl").write_bytes(b"junk\n")
    assert store.append("shown", M, {"id": 1}) == "ok"
    assert (d / "shown.corrupt").read_bytes() == b"junk\n"
    assert store.read("shown", M).value == [{"id": 1}]


def test_c5b_refuse_leaves_the_file(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "strict.json").write_bytes(b"bad")
    for call in (lambda: store.write("strict", M, {}),
                 lambda: store.update("strict", M, lambda v: v)):
        with pytest.raises(StateNotWritten) as e:
            call()
        assert e.value.status == "corrupt"
    assert (d / "strict.json").read_bytes() == b"bad"
    assert not (d / "strict.corrupt").exists()


def test_c5b_seat_state_refuses_by_default(store, data):
    d = data / "state" / "seat"
    d.mkdir(parents=True)
    (d / "seat-pins.json").write_bytes(b"bad")
    assert store.write("seat-pins", SEAT, {}, best_effort=True) == "corrupt"
    assert (d / "seat-pins.json").read_bytes() == b"bad"


def test_a_line_never_goes_to_stdout_when_stderr_is_closed(capsys, monkeypatch):
    """With the descriptor closed Python sets sys.stderr to None; a hook's stdout is its response."""
    monkeypatch.setattr(sys, "stderr", None)
    engram_state._report("a-state", "unreadable", "EIO")
    assert capsys.readouterr().out == ""


def test_c6_oversize_json_keeps_the_old_value_and_says_so_each_time(store, data, capsys):
    store.write("recall", M, {"a": "old"})
    big = {"a": "x" * 500}
    capsys.readouterr()
    for _ in range(2):
        with pytest.raises(StateNotWritten) as e:
            store.write("recall", M, big)
        assert e.value.status == "too_large"
        lines = stderr_lines(capsys)
        assert len(lines) == 1 and "too_large" in lines[0]
    assert store.update("recall", M, lambda v: big, best_effort=True) == "too_large"
    r = store.read("recall", M)
    assert (r.status, r.value) == ("ok", {"a": "old"})


def test_c6_rows_are_trimmed_and_say_so(store, data):
    for i in range(40):
        status = store.append("shown", M, {"i": i, "pad": "x" * 20})
        if status == "trimmed":
            break
    assert status == "trimmed"
    rows = store.read("shown", M).value
    assert rows[-1]["i"] == i
    got = [r["i"] for r in rows]
    assert got == list(range(got[0], i + 1)) and got[0] > 0 and len(got) >= 3
    assert (mdir(data) / "shown.jsonl").stat().st_size <= 400


def test_c6_a_row_that_cannot_fit_is_not_written(store, data):
    store.append("shown", M, {"i": 1})
    assert store.append("shown", M, {"p": "x" * 500}, best_effort=True) == "too_large"
    assert store.read("shown", M).value == [{"i": 1}]


def test_c7_a_held_lock_gives_busy_at_once(store, data):
    store.write("recall", M, {"a": 1})
    p = mdir(data) / "recall.json"
    before = p.read_bytes()
    with Holder(mdir(data) / "recall.lock"):
        start = time.monotonic()
        with pytest.raises(StateNotWritten) as e:
            store.write("recall", M, {"a": 2})
        assert time.monotonic() - start < 0.5
        assert e.value.status == "busy"
        assert p.read_bytes() == before
        assert store.read("recall", M).value == {"a": 1}, "a read takes no lock"


def test_lock_removed_under_us_is_reopened_once(store, data, monkeypatch):
    import fcntl
    real = fcntl.flock
    lock = mdir(data) / "recall.lock"
    calls = []

    def flock(fd, op, times=1):
        real(fd, op)
        if op & fcntl.LOCK_SH:
            return  # the session lock: this cell counts the state's lock file only
        calls.append(1)
        if len(calls) <= times:
            os.unlink(lock)

    monkeypatch.setattr(fcntl, "flock", flock)
    assert store.write("recall", M, {"a": 1}) == "ok"
    assert len(calls) == 2 and lock.exists()
    calls.clear()
    monkeypatch.setattr(fcntl, "flock", lambda fd, op: flock(fd, op, times=99))
    assert store.write("recall", M, {"a": 2}, best_effort=True) == "busy"
    assert len(calls) == 2


KILLED_WRITE = """
import os, signal, sys
import engram_state
def die(*a, **k):
    os.kill(os.getpid(), signal.SIGKILL)
os.replace = die
s = engram_state.StateStore(sys.argv[1], states=[{"name": "recall", "scope": "mind",
    "about": "t", "writers": [], "shape": "json", "where": "state/", "grows": "fixed",
    "sensitive": True}])
s.write("recall", engram_state.Mind("s1"), {"new": 2})
"""


def killed_write(data):
    proc = child(KILLED_WRITE, data)
    proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL


def test_c8_a_killed_write_leaves_the_old_value(store, data):
    store.write("recall", M, {"old": 1})
    killed_write(data)
    assert store.read("recall", M).value == {"old": 1}
    temps = [n for n in os.listdir(mdir(data)) if n.endswith(".tmp")]
    assert len(temps) == 1
    import re
    assert re.fullmatch(r"recall\.json\.[0-9a-f]{16}\.tmp", temps[0])
    assert store.write("recall", M, {"next": 1}) == "ok", "the dead holder's lock does not block"


def _bad_status_cases(data, store):
    """(status, setup context, mind) for every status that is not ok, missing or trimmed."""
    d = mdir(data)
    d.mkdir(parents=True)
    yield "no_mind", None
    (d / "recall.json").mkdir()
    yield "unreadable", M
    (d / "recall.json").rmdir()
    (d / "recall.json").write_bytes(b"x" * 201)
    yield "too_large", M


@pytest.mark.parametrize("which", ["no_mind", "unreadable", "too_large"])
def test_c9_bad_status_has_no_value_and_writes_raise(store, data, which):
    for status, mind in _bad_status_cases(data, store):
        if status != which:
            continue
        r = store.read("recall", mind)
        assert r.status == status
        with pytest.raises(NoValue) as nv:
            r.value
        assert nv.value.status == status
        calls = [lambda **k: store.update("recall", mind, lambda v: v, **k)]
        if status != "too_large":  # a write replaces a file over the limit
            calls.append(lambda **k: store.write("recall", mind, {}, **k))
        for call in calls:
            with pytest.raises(StateNotWritten) as e:
                call()
            assert e.value.status == status
            assert call(best_effort=True) == status
        return
    raise AssertionError("case not reached")


@pytest.mark.parametrize("status", ["corrupt", "busy"])
def test_c9_corrupt_and_busy_writes_raise(store, data, status):
    d = mdir(data)
    d.mkdir(parents=True)
    calls = [lambda **k: store.write("strict", M, {}, **k),
             lambda **k: store.update("strict", M, lambda v: v, **k)]

    def run():
        for call in calls:
            with pytest.raises(StateNotWritten) as e:
                call()
            assert e.value.status == status
            assert call(best_effort=True) == status

    if status == "corrupt":
        (d / "strict.json").write_bytes(b"bad")
        r = store.read("strict", M)
        assert r.status == "corrupt"
        with pytest.raises(NoValue):
            r.value
        run()
    else:
        with Holder(d / "strict.lock"):
            run()
            with Holder(d / "shown.lock"):
                with pytest.raises(StateNotWritten):
                    store.append("shown", M, {})
                assert store.append("shown", M, {}, best_effort=True) == "busy"


def test_c9b_a_caller_that_writes_then_acts_does_not_act_after_busy(store, data):
    acted = []

    def caller():
        store.write("recall", M, {"armed": True})
        acted.append("block")

    with Holder(mdir(data) / "recall.lock"):
        with pytest.raises(StateNotWritten):
            caller()
    assert acted == []
    caller()
    assert acted == ["block"]


def test_c10_one_busy_state_is_named_and_the_others_cleared(store, data, capsys):
    store.write("recall", M, {"a": 1})
    store.append("shown", M, {"a": 1})
    store.write("third", M, {"a": 1})
    store.write("counter", M, {"a": 1})
    capsys.readouterr()
    with Holder(mdir(data) / "recall.lock"):
        start = time.monotonic()
        got = store.on_compact(M)
        assert time.monotonic() - start < 2
    assert got == {"recall": "busy", "shown": "ok", "third": "ok"}
    lines = stderr_lines(capsys)
    assert len(lines) == 1 and "recall" in lines[0] and "busy" in lines[0]
    assert store.read("recall", M).value == {"a": 1}
    assert store.read("shown", M).status == "missing"
    assert store.read("third", M).status == "missing"
    assert store.read("counter", M).value == {"a": 1}, "keep is not cleared"


def test_c10_the_wait_is_for_the_whole_call(store, data):
    for name in ("recall", "third"):
        store.write(name, M, {})
    store.append("shown", M, {})
    d = mdir(data)
    with Holder(d / "recall.lock", d / "shown.lock", d / "third.lock"):
        start = time.monotonic()
        got = store.on_compact(M)
        took = time.monotonic() - start
    assert set(got.values()) == {"busy"}
    assert 0.8 < took < 2


def test_c10_waits_a_short_time_for_a_lock(store, data):
    import threading
    store.write("recall", M, {"a": 1})
    holder = Holder(mdir(data) / "recall.lock")
    proc = holder.__enter__()
    timer = threading.Timer(0.2, proc.kill)
    timer.start()
    try:
        assert store.on_compact(M)["recall"] == "ok"
    finally:
        timer.cancel()
        holder.__exit__()


def test_on_compact_with_no_folder_makes_nothing(store, data):
    assert store.on_compact(M) == {"recall": "missing", "shown": "missing", "third": "missing"}
    assert listing(data) == {}


def test_c11_a_mind_keeps_the_value_it_started_with(store, data):
    store.write("seat-pins", SEAT, {"pins": [1]})
    b = Mind("s2")
    assert store.read("pins", b).value == {"pins": [1]}
    assert (mdir(data, "s2") / "pins.json").exists(), "saved by a mere read"
    store.write("seat-pins", SEAT, {"pins": [2]})
    r = store.read("pins", b)
    assert (r.status, r.value) == ("ok", {"pins": [1]})


def test_c11_missing_seat_value_is_saved_too(store, data):
    r = store.read("pins", M)
    assert (r.status, r.value) == ("missing", {})
    store.write("seat-pins", SEAT, {"pins": [2]})
    assert store.read("pins", M).value == {}


def test_c11_update_starts_from_the_seat_value(store, data):
    store.write("seat-pins", SEAT, {"pins": [1]})
    assert store.update("pins", M, lambda v: dict(v, more=True)) == "ok"
    assert store.read("pins", M).value == {"pins": [1], "more": True}


def test_c11_no_value_when_the_copy_cannot_be_saved(store, data):
    store.write("seat-pins", SEAT, {"pins": [1]})
    with Holder(mdir(data) / "pins.lock"):
        r = store.read("pins", M)
    assert r.status == "busy"
    with pytest.raises(NoValue):
        r.value


def test_c11_an_unreadable_seat_value_is_not_copied(store, data):
    p = data / "state" / "seat" / "seat-pins.json"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"bad")
    r = store.read("pins", M)
    assert r.status == "corrupt"
    assert not (mdir(data) / "pins.json").exists()


def test_rebuild_is_used_for_missing_and_after_set_aside(store, data):
    r = store.read("rebuilt", M)
    assert (r.status, r.value) == ("missing", {"n": 42})
    d = mdir(data)
    d.mkdir(parents=True, exist_ok=True)
    (d / "rebuilt.json").write_bytes(b"bad")
    store.update("rebuilt", M, lambda v: {"n": v["n"] + 1})
    assert store.read("rebuilt", M).value == {"n": 43}


def test_rows_half_a_line_does_not_eat_the_next_one(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "shown.jsonl").write_bytes(b'{"i": 1}\n{"i": 2')
    assert store.append("shown", M, {"i": 3}) == "ok"
    r = store.read("shown", M)
    assert r.value == [{"i": 1}, {"i": 3}]
    assert r.skipped_rows == 1


def test_values_must_match_the_shape(store, data):
    with pytest.raises(TypeError):
        store.write("recall", M, [1])
    with pytest.raises(TypeError):
        store.write("shown", M, {})
    with pytest.raises(TypeError):
        store.update("recall", M, lambda v: None)
    assert store.write("shown", M, [{"i": 1}]) == "ok"
    assert store.update("shown", M, lambda rows: rows + [{"i": 2}]) == "ok"
    assert store.read("shown", M).value == [{"i": 1}, {"i": 2}]


COUNT = """
import os, random, sys, time
import engram_state
s = engram_state.StateStore(sys.argv[1], states=[{"name": "counter", "scope": "mind",
    "about": "t", "writers": [], "shape": "json", "where": "state/", "grows": "fixed",
    "sensitive": True}])
def bump(v):
    time.sleep(0.001)
    return {"n": v.get("n", 0) + 1}
print("ready", flush=True)
sys.stdin.read()
for _ in range(20):
    while s.update("counter", engram_state.Mind("s1"), bump, best_effort=True) == "busy":
        time.sleep(random.random() * 0.01)
"""


def test_race_twenty_processes_count_to_400(store, data):
    procs = [child(COUNT, data) for _ in range(20)]
    for p in procs:
        assert p.stdout.readline().strip() == "ready"
    for p in procs:
        p.stdin.close()
    for p in procs:
        assert p.wait(timeout=120) == 0
    assert store.read("counter", M).value == {"n": 400}


def test_paths_say_whose_state_it_is(store, data):
    store.write("recall", M, {})
    store.write("recall", H, {})
    store.write("recall", Mind("s1", "main"), {})
    store.write("seat-pins", SEAT, {})
    assert (mdir(data) / "recall.json").is_file()
    assert (mdir(data, mind="helper-a1") / "recall.json").is_file()
    assert (mdir(data, mind="helper-main") / "recall.json").is_file()
    assert (data / "state" / "seat" / "seat-pins.json").is_file()


def test_from_hook_and_from_server(monkeypatch):
    assert Mind.from_hook({"session_id": "s1"}) == Mind("s1")
    assert Mind.from_hook({"session_id": "s1", "agent_id": "a1", "hook_event_name": "Stop"}) == H
    assert Mind.from_hook({}) is None
    assert Mind.from_hook(None) is None
    for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    assert Mind.from_server() is None
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc-123")
    assert Mind.from_server() == Mind("abc-123")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "../x")
    assert Mind.from_server() is None


def test_a_data_dir_that_cannot_be_opened_is_unreadable(tmp_path):
    s = StateStore(tmp_path / "absent", states=STATES)
    assert s.read("recall", M).status == "unreadable"
    assert s.write("recall", M, {}, best_effort=True) == "unreadable"
    assert os.listdir(tmp_path) == []
    assert StateStore(None, states=STATES).read("recall", M).status == "unreadable"


def test_module_level_relative_home_is_unreadable_and_makes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENGRAM_HOME", "relative")
    monkeypatch.setattr(engram_state, "STATES", STATES)
    assert engram_state.read("recall", M).status == "unreadable"
    assert os.listdir(tmp_path) == []


# ---------------------------------------------------------------- failures and replacements

def test_a_failure_after_the_lock_is_taken_leaks_nothing(store, monkeypatch):
    store.write("recall", M, {"a": 1})
    real = os.dup
    failed = []

    def dup(fd):
        if not failed:
            failed.append(1)
            raise OSError(errno.EMFILE, "no more")
        return real(fd)

    before = len(os.listdir("/dev/fd"))
    monkeypatch.setattr(os, "dup", dup)
    assert store.write("recall", M, {"a": 2}, best_effort=True) == "unreadable"
    assert failed and len(os.listdir("/dev/fd")) == before
    assert store.write("recall", M, {"a": 3}) == "ok", "the lock was let go"


BAD = {"json": ("recall", "recall.json", b"bad \xff\r\n bytes"), "rows": ("shown", "shown.jsonl", b"junk \xff\r\n")}
REPLACING = {
    "write": ("json", lambda s: s.write("recall", M, {"a": 1})),
    "update": ("json", lambda s: s.update("recall", M, lambda v: {"a": 1})),
    "append": ("rows", lambda s: s.append("shown", M, {"i": 1})),
}


def _fail_writing(monkeypatch, suffix):
    real = engram_state.atomic_write_text

    def full(path, text, **kw):
        if path.endswith(suffix):
            raise OSError(errno.ENOSPC, "no space")
        return real(path, text, **kw)

    monkeypatch.setattr(engram_state, "atomic_write_text", full)


@pytest.mark.parametrize("call", REPLACING)
def test_a_write_that_fails_after_the_set_aside_does_not_look_like_a_first_run(store, data, monkeypatch, call):
    shape, do = REPLACING[call]
    name, fname, bad = BAD[shape]
    d = mdir(data)
    d.mkdir(parents=True)
    (d / fname).write_bytes(bad)
    with monkeypatch.context() as m:
        _fail_writing(m, fname)
        with pytest.raises(StateNotWritten):
            do(store)
    assert store.read(name, M).status == "corrupt"
    assert (d / fname).read_bytes() == bad
    assert do(store) == "ok"
    assert (d / (name + ".corrupt")).read_bytes() == bad, "every byte is kept"
    assert store.read(name, M).status == "ok"


@pytest.mark.parametrize("call", REPLACING)
def test_nothing_is_replaced_when_the_bad_bytes_cannot_be_kept(store, data, monkeypatch, call):
    shape, do = REPLACING[call]
    name, fname, bad = BAD[shape]
    d = mdir(data)
    d.mkdir(parents=True)
    (d / fname).write_bytes(bad)
    _fail_writing(monkeypatch, ".corrupt")
    with pytest.raises(StateNotWritten) as e:
        do(store)
    assert e.value.status == "corrupt"
    assert (d / fname).read_bytes() == bad


def test_a_write_killed_after_the_set_aside_does_not_look_like_a_first_run(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_bytes(b"bad")
    code = KILLED_WRITE.replace("os.replace = die", """real = os.replace
def second(src, dst, **kw):
    if dst == "recall.json":
        die()
    return real(src, dst, **kw)
os.replace = second""")
    proc = child(code, data)
    proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    assert (d / "recall.corrupt").read_bytes() == b"bad"
    assert store.read("recall", M).status == "corrupt"


def test_an_update_function_that_fails_sets_nothing_aside(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_bytes(b"bad")

    def fn(value):
        raise KeyError("the caller's own error")

    with pytest.raises(KeyError):
        store.update("recall", M, fn)
    assert (d / "recall.json").read_bytes() == b"bad"
    assert not (d / "recall.corrupt").exists()


def test_an_append_that_cannot_write_says_so(store, monkeypatch):
    store.append("shown", M, {"i": 1})

    def full(fd, data):
        raise OSError(errno.ENOSPC, "no space")

    with monkeypatch.context() as m:
        m.setattr(os, "write", full)
        status = store.append("shown", M, {"i": 2}, best_effort=True)
    assert status == "unreadable"
    assert store.read("shown", M).value == [{"i": 1}]


def test_an_append_written_in_pieces_is_whole(store, data, monkeypatch):
    real = os.write
    with monkeypatch.context() as m:
        m.setattr(os, "write", lambda fd, data: real(fd, data[:3]))
        assert store.append("shown", M, {"i": 12345}) == "ok"
    assert store.read("shown", M).value == [{"i": 12345}]
    assert (mdir(data) / "shown.jsonl").read_bytes() == b'{"i": 12345}\n'


def _json_of(size):
    value = {"a": "x" * (size - len(json.dumps({"a": ""})))}
    assert len(json.dumps(value)) == size
    return value


def _row_of(size):
    """A row whose line, with its newline, has `size` bytes."""
    return _json_of(size - 1)


def test_the_json_limit_is_exact(store, data):
    assert store.write("recall", M, _json_of(200)) == "ok"
    assert store.read("recall", M).value == _json_of(200)
    assert store.write("recall", M, _json_of(201), best_effort=True) == "too_large"
    (mdir(data) / "recall.json").write_text(json.dumps(_json_of(201)))
    assert store.read("recall", M).status == "too_large"


def test_the_rows_limit_is_exact(store):
    assert store.append("shown", M, _row_of(400)) == "ok"
    assert store.append("shown", M, _row_of(401), best_effort=True) == "too_large"
    assert store.read("shown", M).value == [_row_of(400)]
    for last, status in ((100, "ok"), (101, "trimmed")):
        assert store.write("shown", M, [_row_of(100)] * 3) == "ok"
        assert store.append("shown", M, _row_of(last)) == status
        assert store.write("shown", M, [_row_of(100)] * 3 + [_row_of(last)]) == status


def test_a_trim_drops_the_oldest_half_rounded_up(store):
    rows = [dict(_row_of(80), i=i) for i in range(5)]
    assert store.write("shown", M, rows) == "trimmed"
    assert [r["i"] for r in store.read("shown", M).value] == [3, 4]


def test_one_good_row_among_bad_ones_is_not_corrupt(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "shown.jsonl").write_bytes(b'junk\njunk\n{"i": 1}\njunk\n')
    r = store.read("shown", M)
    assert (r.status, r.value, r.skipped_rows) == ("ok", [{"i": 1}], 3)


def test_a_lock_file_replaced_under_us_is_not_trusted(store, data, monkeypatch):
    import fcntl
    real = fcntl.flock
    lock = mdir(data) / "recall.lock"
    calls = []

    def flock(fd, op):
        real(fd, op)
        if op & fcntl.LOCK_SH:
            return  # the session lock: this cell counts the state's lock file only
        calls.append(1)
        if len(calls) == 1:
            other = lock.with_name("other")
            other.touch(mode=0o600)
            os.replace(other, lock)

    monkeypatch.setattr(fcntl, "flock", flock)
    assert store.write("recall", M, {"a": 1}) == "ok"
    assert len(calls) == 2, "the lock now at the name was taken"


ROWS_COPY = [_entry("seat-log", scope="seat", shape="rows"),
             _entry("log", shape="rows", starts_from="seat-log", max_bytes=100)]


def test_first_touch_answers_what_it_saved(data, capsys):
    s = StateStore(data, states=ROWS_COPY)
    s.write("seat-log", SEAT, [{"i": i, "v": MARKER} for i in range(6)])
    capsys.readouterr()
    first = s.read("log", M)
    lines = stderr_lines(capsys)
    second = s.read("log", M)
    assert first.status == "ok"
    assert first.value == second.value
    assert [r["i"] for r in first.value] == [3, 4, 5]
    assert lines == ["[engram state] log: 3 rows dropped to fit the limit"]


@pytest.mark.parametrize("name,fname,new", [
    ("recall", "recall.json", {"a": 1}),
    ("shown", "shown.jsonl", [{"i": 1}]),
    ("strict", "strict.json", {"a": 1}),
])
def test_write_replaces_an_oversize_file(store, data, capsys, name, fname, new):
    p = mdir(data) / fname
    p.parent.mkdir(parents=True)
    p.write_bytes(b"x" * 1000 if name != "strict" else b"x" * (70 * 1024))
    assert store.write(name, M, new) == "ok"
    assert stderr_lines(capsys) == ["[engram state] %s: the file over the limit was replaced" % name]
    r = store.read(name, M)
    assert (r.status, r.value) == ("ok", new)


def test_update_leaves_an_oversize_file(store, data):
    p = mdir(data) / "recall.json"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"x" * 1000)
    with pytest.raises(StateNotWritten) as e:
        store.update("recall", M, lambda v: {"a": 1})
    assert e.value.status == "too_large"
    assert p.read_bytes() == b"x" * 1000


def _plant_rows(data, blob):
    p = mdir(data) / "shown.jsonl"
    p.parent.mkdir(parents=True)
    p.write_bytes(blob)
    return p


TWO_BAD = b'{"i": 1}\nMARKERWORD\n{"i": 2}\nMARKERWORD too\n'


@pytest.mark.parametrize("call", [
    lambda s: s.update("shown", M, lambda rows: rows),
    lambda s: s.write("shown", M, [{"i": 9}]),
], ids=["update", "write"])
def test_a_rewrite_says_how_many_unreadable_rows_it_lost(store, data, capsys, call):
    p = _plant_rows(data, TWO_BAD)
    assert call(store) == "ok"
    assert MARKER not in p.read_text()
    assert stderr_lines(capsys) == ["[engram state] shown: 2 unreadable rows dropped"]


def test_a_trimming_append_says_how_many_unreadable_rows_it_lost(store, data, capsys):
    p = _plant_rows(data, TWO_BAD + b"".join(b'{"i": %d}\n' % i for i in range(3, 38)))
    assert 380 < p.stat().st_size <= 400, "under the limit, and no room for one more row"
    assert store.append("shown", M, {"i": "a long new row"}) == "trimmed"
    assert stderr_lines(capsys) == ["[engram state] shown: 2 unreadable rows dropped"]


def test_an_append_that_does_not_rewrite_is_silent(store, data, capsys):
    p = _plant_rows(data, TWO_BAD)
    assert store.append("shown", M, {"i": 3}) == "ok"
    assert p.read_bytes() == TWO_BAD + b'{"i": 3}\n'
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("call", [
    lambda s: s.read("pins", M),
    lambda s: s.update("pins", M, lambda v: v, best_effort=True),
], ids=["read", "update"])
def test_a_bad_seat_value_is_reported_under_the_seat_state(store, data, capsys, call):
    p = data / "state" / "seat" / "seat-pins.json"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"bad")
    call(store)
    assert stderr_lines(capsys) == ["[engram state] seat-pins: corrupt"]


def test_on_compact_with_no_mind_prints_nothing(store, data, capsys):
    assert store.on_compact(None) == {"recall": "no_mind", "shown": "no_mind", "third": "no_mind"}
    assert stderr_lines(capsys) == []
    assert listing(data) == {}


def test_a_folder_removed_between_open_and_lock_is_made_again(store, data, monkeypatch):
    store.write("recall", M, {"a": 1})
    real = engram_state._take_lock
    calls = []

    def take_lock(folder_fd, name, deadline=None):
        calls.append(1)
        if len(calls) == 1:
            shutil.rmtree(mdir(data))
        return real(folder_fd, name, deadline)

    monkeypatch.setattr(engram_state, "_take_lock", take_lock)
    assert store.write("recall", M, {"a": 2}) == "ok"
    assert len(calls) == 2
    assert store.read("recall", M).value == {"a": 2}


def test_a_session_folder_removed_after_its_lock_gives_busy(store, data, monkeypatch):
    store.write("recall", M, {"a": 1})
    real = engram_state._take_lock
    calls = []

    def take_lock(folder_fd, name, deadline=None):
        calls.append(1)
        if len(calls) == 1:
            shutil.rmtree(sdir(data))
        return real(folder_fd, name, deadline)

    monkeypatch.setattr(engram_state, "_take_lock", take_lock)
    before = _fd_count()
    assert store.write("recall", M, {"a": 2}, best_effort=True) == "busy"
    assert _fd_count() == before
    assert not sdir(data).exists()
    assert store.write("recall", M, {"a": 3}) == "ok"


def test_first_touch_looks_again_under_the_lock(store, data, monkeypatch):
    store.write("seat-pins", SEAT, {"from": "seat"})
    real = store._locked

    @contextlib.contextmanager
    def another_writer_first(entry, parts):
        StateStore(data, states=STATES).write("pins", M, {"from": "another writer"})
        with real(entry, parts) as fd:
            yield fd

    monkeypatch.setattr(store, "_locked", another_writer_first)
    r = store.read("pins", M)
    assert (r.status, r.value) == ("ok", {"from": "another writer"})
    assert json.loads((mdir(data) / "pins.json").read_text()) == {"from": "another writer"}


# ---------------------------------------------------------------- S1

BAD_IDS = ["", ".", "..", "a/b", "a\\b", "a\x00b", "a\n", "a b", "unknown", "ABC", "a" * 65, "-a", 5,
           None, ["a"]]


@pytest.mark.parametrize("bad", BAD_IDS, ids=repr)
def test_s1_bad_id_is_no_mind_and_makes_nothing(store, data, bad):
    assert Mind.from_hook({"session_id": bad}) is None
    assert Mind.from_hook({"session_id": "s1", "agent_id": bad}) is None, "never the main mind"
    for mind in (Mind(bad), Mind("s1", bad) if bad is not None else Mind(None)):
        assert store.read("recall", mind).status == "no_mind"
        assert store.write("recall", mind, {}, best_effort=True) == "no_mind"
        assert store.update("recall", mind, lambda v: {"ran": 1}, best_effort=True) == "no_mind"
        assert store.append("shown", mind, {}, best_effort=True) == "no_mind"
        assert store.read("pins", mind).status == "no_mind"
        assert set(store.on_compact(mind).values()) == {"no_mind"}
    assert listing(data) == {}


def test_s1_longest_good_id(store):
    assert store.write("recall", Mind("a" * 64, "0_-"), {}) == "ok"


# ---------------------------------------------------------------- S2

def _victim(tmp_path):
    v = tmp_path / "victim"
    v.mkdir()
    (v / "recall.json").write_text('{"victim": 1}')
    (v / "recall.json").chmod(0o644)
    v.chmod(0o755)
    return v


@pytest.mark.parametrize("level", ["state", "state/minds", "state/minds/s1", "state/minds/s1/main"])
def test_s2_a_link_at_any_level_is_refused(store, data, tmp_path, level):
    v = _victim(tmp_path)
    link = data / level
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(v)
    before = listing(v)
    mode = v.stat().st_mode
    assert store.read("recall", M).status == "unreadable"
    with pytest.raises(StateNotWritten) as e:
        store.write("recall", M, {"x": 1})
    assert e.value.status == "unreadable"
    assert store.append("shown", M, {}, best_effort=True) == "unreadable"
    assert store.read("pins", M).status == "unreadable"
    assert store.on_compact(M)["recall"] == "unreadable"
    assert listing(v) == before and v.stat().st_mode == mode


@pytest.mark.parametrize("planted,name", [
    ("recall.json", "recall"), ("recall.lock", "recall"), ("shown.jsonl", "shown"),
    ("shown.lock", "shown"),
])
def test_s2_a_link_in_place_of_a_file_or_lock_is_refused(store, data, tmp_path, planted, name):
    v = _victim(tmp_path)
    d = mdir(data)
    d.mkdir(parents=True)
    (d / planted).symlink_to(v / "recall.json")
    before = listing(v)
    mode = (v / "recall.json").stat().st_mode
    if planted.endswith((".json", ".jsonl")):
        assert store.read(name, M).status == "unreadable"
    call = store.append if name == "shown" else store.write
    with pytest.raises(StateNotWritten) as e:
        call(name, M, {"x": 1})
    assert e.value.status == "unreadable"
    assert listing(v) == before and (v / "recall.json").stat().st_mode == mode
    assert (d / planted).is_symlink()


def test_s2_a_hard_link_is_refused(store, data, tmp_path):
    v = _victim(tmp_path)
    d = mdir(data)
    d.mkdir(parents=True)
    os.link(v / "recall.json", d / "shown.jsonl")
    assert store.append("shown", M, {}, best_effort=True) == "unreadable"
    assert (v / "recall.json").read_text() == '{"victim": 1}'


def test_s2_a_link_at_the_temp_name_is_refused(store, data, tmp_path, monkeypatch):
    v = _victim(tmp_path)
    store.write("recall", M, {"old": 1})
    monkeypatch.setattr(engram_config_io.secrets, "token_hex", lambda n: "0" * 16)
    (mdir(data) / ("recall.json." + "0" * 16 + ".tmp")).symlink_to(v / "recall.json")
    before = listing(v)
    assert store.write("recall", M, {"new": 1}, best_effort=True) == "unreadable"
    assert listing(v) == before
    assert store.read("recall", M).value == {"old": 1}


def test_s2_a_link_at_the_corrupt_slot_is_replaced(store, data, tmp_path):
    v = _victim(tmp_path)
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_bytes(b"bad")
    (d / "recall.corrupt").symlink_to(v / "recall.json")
    before = listing(v)
    assert store.write("recall", M, {"a": 1}) == "ok"
    assert listing(v) == before
    assert not (d / "recall.corrupt").is_symlink()
    assert (d / "recall.corrupt").read_bytes() == b"bad"


def test_s2_a_data_dir_that_is_a_link_still_works(data, tmp_path):
    link = tmp_path / "home"
    link.symlink_to(data)
    s = StateStore(link, states=STATES)
    assert s.write("recall", M, {"a": 1}) == "ok"
    assert s.read("recall", M).value == {"a": 1}
    assert (mdir(data) / "recall.json").is_file()


def _calls(tree, dotted):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == dotted:
            yield node


def test_s2_source_guard_every_write_and_open_is_bound():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    writes = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
              and ast.unparse(c.func).endswith("atomic_write_text")]
    assert writes
    for c in writes:
        kw = {k.arg: ast.unparse(k.value) for k in c.keywords}
        assert "dir_fd" in kw and kw["dir_fd"] != "None"
        assert kw.get("follow_symlinks") == "False"
        assert kw.get("mode") == "384"  # ast.unparse prints 0o600 as a decimal
    opens = list(_calls(tree, "os.open"))
    assert opens
    for c in opens:
        assert "O_NOFOLLOW" in ast.unparse(c.args[1]), ast.unparse(c)
    assert not list(_calls(tree, "open")), "no path-based open in the module"


# ---------------------------------------------------------------- S3

def test_s3_wide_modes_are_narrowed_by_one_call(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_text("{}")
    (d / "recall.json").chmod(0o644)
    levels = [data / "state", data / "state" / "minds", d.parent, d]
    for p in levels:
        p.chmod(0o755)
    data.chmod(0o755)
    assert store.read("recall", M).status == "ok"
    assert [stat.S_IMODE(p.stat().st_mode) for p in levels] == [0o700] * 4
    assert stat.S_IMODE((d / "recall.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(data.stat().st_mode) == 0o755, "the data dir is not ours to change"


def test_s3_new_files_and_folders_are_private(store, data):
    old = os.umask(0)
    try:
        store.write("recall", M, {})
        store.append("shown", M, {})
    finally:
        os.umask(old)
    for base, dirs, files in os.walk(data / "state"):
        assert stat.S_IMODE(os.stat(base).st_mode) == 0o700
        for f in files:
            assert stat.S_IMODE(os.stat(os.path.join(base, f)).st_mode) == 0o600, f


def test_s3_another_owner_is_refused(store, data, monkeypatch):
    store.write("recall", M, {})
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    assert store.read("recall", M).status == "unreadable"
    assert store.write("recall", M, {}, best_effort=True) == "unreadable"


def test_s3_default_acl_is_not_left_below_the_data_dir(store, data):
    if not (shutil.which("setfacl") and shutil.which("getfacl")):
        pytest.skip("setfacl/getfacl are not on this machine")
    done = subprocess.run(["setfacl", "-m", "u:nobody:rwx", "-d", "-m", "u:nobody:rwx", str(data)],
                          capture_output=True, text=True)
    if done.returncode:
        pytest.skip("this filesystem takes no ACL")
    store.write("recall", M, {})
    store.write("recall", M, {"again": 1})
    store.append("shown", M, {})
    store.write("seat-pins", SEAT, {})
    found = 0
    for base, dirs, files in os.walk(data / "state"):
        for p in [base] + [os.path.join(base, f) for f in files]:
            out = subprocess.run(["getfacl", "-p", p], capture_output=True, text=True, check=True).stdout
            found += 1
            assert not [x for x in out.splitlines() if x.startswith("default:")], out
            mask = [x for x in out.splitlines() if x.startswith("mask::")]
            for line in out.splitlines():
                if line.startswith("user:nobody:"):
                    assert "#effective:---" in line or (mask and mask[0] == "mask::---"), out
    assert found > 5


# ---------------------------------------------------------------- S4

@pytest.mark.parametrize("name,fname", [("recall", "recall.json"), ("shown", "shown.jsonl")])
def test_s4_a_huge_file_is_not_read_through(store, data, monkeypatch, name, fname):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / fname).write_bytes(b"x" * (10 * 1024 * 1024))
    limit = {"recall": 200, "shown": 400}[name]
    got = []
    real_read, real_pread = os.read, os.pread

    def read(fd, n):
        b = real_read(fd, n)
        got.append(len(b))
        return b

    def pread(fd, n, off):
        b = real_pread(fd, n, off)
        got.append(len(b))
        return b

    monkeypatch.setattr(os, "read", read)
    monkeypatch.setattr(os, "pread", pread)
    assert store.read(name, M).status == "too_large"
    assert 0 < sum(got) <= limit + 1


def test_s4_an_oversize_file_with_no_row_at_its_end_is_left(store, data):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "shown.jsonl").write_bytes(b"x" * 1000)
    assert store.append("shown", M, {}, best_effort=True) == "too_large"
    assert (d / "shown.jsonl").read_bytes() == b"x" * 1000


def test_an_error_from_the_update_function_is_the_callers(store, data):
    def fn(value):
        raise FileNotFoundError("mine")

    with pytest.raises(FileNotFoundError, match="mine"):
        store.update("recall", M, fn)
    assert store.write("recall", M, {}) == "ok", "the lock was let go"


def test_s4_rows_over_the_limit_are_trimmed_from_a_bounded_tail(store, data, monkeypatch):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "shown.jsonl").write_bytes(b"".join(b'{"i": %d}\n' % i for i in range(100000)))
    got = []
    real_read, real_pread = os.read, os.pread
    monkeypatch.setattr(os, "read", lambda fd, n: (lambda b: (got.append(len(b)), b)[1])(real_read(fd, n)))
    monkeypatch.setattr(os, "pread",
                        lambda fd, n, o: (lambda b: (got.append(len(b)), b)[1])(real_pread(fd, n, o)))
    assert store.append("shown", M, {"i": "new"}) == "trimmed"
    assert sum(got) <= 401
    monkeypatch.undo()
    rows = store.read("shown", M).value
    assert rows[-1] == {"i": "new"} and rows[-2] == {"i": 99999}


def test_s4_helper_folder_1001_gets_no_state(store, data, capsys):
    base = data / "state" / "minds" / "s1"
    base.mkdir(parents=True)
    (base / "main").mkdir()
    for i in range(999):
        (base / ("helper-%d" % i)).mkdir()
    assert store.write("recall", Mind("s1", "n999"), {}) == "ok", "the 1000th"
    capsys.readouterr()
    assert store.write("recall", Mind("s1", "over"), {}, best_effort=True) == "too_large"
    assert len(stderr_lines(capsys)) == 1
    assert not (base / "helper-over").exists()
    assert store.read("recall", Mind("s1", "over")).status == "too_large"
    assert store.write("recall", Mind("s1", "n999"), {"a": 1}) == "ok", "an old one still works"
    assert store.write("recall", M, {}) == "ok"


# ---------------------------------------------------------------- S5

def test_s5_source_guard_no_recursive_delete():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    used |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            used |= {a.name for a in node.names}
        if isinstance(node, ast.ImportFrom):
            used |= {node.module} | {a.name for a in node.names}
    assert not used & {"rmtree", "walk", "fwalk", "shutil", "subprocess", "removedirs", "system"}


def test_s5_a_lock_left_by_a_killed_holder_does_not_block(store, data):
    with Holder(mdir(data) / "recall.lock"):
        pass
    assert (mdir(data) / "recall.lock").exists()
    assert store.write("recall", M, {}) == "ok"


# ---------------------------------------------------------------- S6

def test_s6_a_corrupted_and_set_aside_value_is_on_no_line(store, data, capsys):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / "recall.json").write_text(MARKER + " not json")
    store.read("recall", M)
    store.write("recall", M, {"a": MARKER})
    assert MARKER in (d / "recall.corrupt").read_text()
    err = capsys.readouterr().err
    assert err and MARKER not in err and "minds" not in err
    assert MARKER not in engram_state.render_readme(STATES)


def test_s6_no_value_on_stderr_or_in_a_message_for_any_status(store, data, capsys, tmp_path):
    seen, texts = set(), []
    d = mdir(data)

    def note(result_or_status):
        seen.add(getattr(result_or_status, "status", result_or_status))

    def raises(fn):
        try:
            fn()
        except (StateNotWritten, NoValue) as exc:
            import traceback
            note(exc.status)
            texts.append(str(exc) + repr(exc))
            texts.append("".join(traceback.format_exception_only(type(exc), exc)))
            assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)

    note(store.read("recall", M))
    note(store.write("recall", M, {"v": MARKER}))
    note(store.read("recall", M))
    for i in range(20):
        note(store.append("shown", M, {"v": MARKER, "i": i}))
    raises(lambda: store.write("recall", None, {"v": MARKER}))
    note(store.read("recall", Mind(MARKER)))
    raises(lambda: store.write("recall", M, {"v": MARKER * 100}))
    raises(lambda: store.append("shown", M, {"v": MARKER * 100}))
    with Holder(d / "recall.lock"):
        raises(lambda: store.write("recall", M, {"v": MARKER}))
    (d / "recall.json").write_text(MARKER)
    raises(lambda: store.read("recall", M).value)
    (d / "strict.json").write_text(MARKER)
    raises(lambda: store.write("strict", M, {"v": MARKER}))
    (d / "third.json").mkdir()
    (d / "third.json" / MARKER).write_text(MARKER)
    raises(lambda: store.write("third", M, {"v": MARKER}))
    store.on_compact(M)
    (d / "counter.json").symlink_to(tmp_path / MARKER)
    raises(lambda: store.write("counter", M, {"v": MARKER}))
    assert seen >= {"ok", "missing", "trimmed", "no_mind", "unreadable", "corrupt", "too_large", "busy"}
    err = capsys.readouterr().err
    assert err
    for text in [err] + texts + [engram_state.render_readme(STATES)]:
        assert MARKER not in text
        assert "minds/" not in text or text == engram_state.render_readme(STATES)
    for line in err.splitlines():
        assert line.startswith("[engram state] ")


def test_stderr_line_names_state_status_and_errno(store, data, capsys):
    (mdir(data) / "recall.json").mkdir(parents=True)
    store.read("recall", M)
    lines = stderr_lines(capsys)
    assert lines == ["[engram state] recall: unreadable (%s)" % errno.errorcode[errno.EISDIR]]


# ---------------------------------------------------------------- README

def test_readme_is_the_generated_text():
    assert README.read_text(encoding="utf-8") == engram_state.render_readme(engram_state.STATES)


def test_readme_option_prints_the_same_text():
    out = subprocess.run([sys.executable, str(MODULE), "--readme"], capture_output=True, text=True,
                         check=True).stdout
    assert out == README.read_text(encoding="utf-8")


def test_readme_says_what_the_design_asks():
    text = README.read_text(encoding="utf-8")
    flat = " ".join(text.split())
    for part in ("Is this for the whole seat, or for one mind?", "helper-<agent id>",
                 "session echo", "sub-agent echo", "cannot tell a helper",
                 "reopened", "already in my context"):
        assert part in flat, part
    for part in ("7 later dates", "A state may live in a session folder only if a missing one is safe for an old "
                 "session with a long transcript: at most something is repeated, never a wrong decision, and never a "
                 "warning that stays silent", "far ahead on all eight dates", "wrong at some of the eight looks, ahead or behind",
                 "resumed only after eight dates on which it was found due",
                 "once a week", "longer than the hook's wait"):
        assert part in flat.replace("*", ""), part
    record = next(e for e in engram_state.STATES if e["name"] == "transcript-path")
    for words in (record["lost"], record["when_missing"]):
        assert words in flat, words
    for e in engram_state.STATES:
        assert "`%s`" % e["name"] in text


# ---------------------------------------------------------------- an append that fails half way

# name, mind, file below the data directory, lock file below it
CUT_STATES = {
    "seat": ("seat-log", SEAT, "state/seat/seat-log.jsonl", "state/seat/seat-log.lock"),
    "mind": ("shown", M, "state/minds/s1/main/shown.jsonl", "state/minds/s1/main/shown.lock"),
}
# the bytes before (None: no file) and the rows a read then gives
CUT_BEFORE = {
    "new": (None, []),
    "rows": (b'{"i": 1}\n{"i": 2}\n', [{"i": 1}, {"i": 2}]),
    "no-line-end": (b'{"i": 1}\n{"i": 2}', [{"i": 1}, {"i": 2}]),
}


def _write_part_then_fail(monkeypatch, exc):
    """os.write takes 4 bytes, then raises `exc`. Returns the list of calls."""
    real = os.write
    calls = []

    def write(fd, data):
        calls.append(1)
        if len(calls) == 1:
            return real(fd, data[:4])
        raise exc

    monkeypatch.setattr(os, "write", write)
    return calls


def _lock_is_held(path):
    import fcntl
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


@pytest.mark.parametrize("before", CUT_BEFORE)
@pytest.mark.parametrize("who", CUT_STATES)
def test_an_append_that_fails_half_way_leaves_the_old_rows(store, data, monkeypatch, capsys, who, before):
    name, mind, rel, lock = CUT_STATES[who]
    blob, rows = CUT_BEFORE[before]
    p = data / rel
    if blob is not None:
        p.parent.mkdir(parents=True)
        p.write_bytes(blob)
    real_cut = os.ftruncate
    held = []

    def cut(fd, size):
        held.append(_lock_is_held(data / lock))
        real_cut(fd, size)

    with monkeypatch.context() as m:
        calls = _write_part_then_fail(m, OSError(errno.ENOSPC, "no space"))
        m.setattr(os, "ftruncate", cut)
        with pytest.raises(StateNotWritten) as e:
            store.append(name, mind, {"i": 3})
    assert len(calls) == 2, "a part was written before the failure"
    assert e.value.status == "unreadable"
    assert stderr_lines(capsys) == ["[engram state] %s: unreadable (ENOSPC)" % name]
    assert p.read_bytes() == (blob or b"")
    assert held == [True], "cut once, under the lock"
    r = store.read(name, mind)
    assert (r.status, r.value, r.skipped_rows) == ("ok", rows, 0)
    assert store.append(name, mind, {"i": 3}) == "ok"
    assert store.read(name, mind).value == rows + [{"i": 3}]


@pytest.mark.parametrize("who", CUT_STATES)
def test_a_cut_that_fails_too_does_not_hide_the_write_error(store, data, monkeypatch, capsys, who):
    name, mind, rel, _lock = CUT_STATES[who]
    store.append(name, mind, {"i": 1})
    cuts = []

    def no_cut(fd, size):
        cuts.append(size)
        raise OSError(errno.EIO, "no cut")

    with monkeypatch.context() as m:
        _write_part_then_fail(m, OSError(errno.ENOSPC, "no space"))
        m.setattr(os, "ftruncate", no_cut)
        assert store.append(name, mind, {"i": 2}, best_effort=True) == "unreadable"
    assert cuts == [len(b'{"i": 1}\n')]
    assert stderr_lines(capsys) == ["[engram state] %s: unreadable (ENOSPC)" % name]
    assert (data / rel).read_bytes() == b'{"i": 1}\n{"i"', "nothing could take the part away"


def test_an_append_stopped_by_any_error_leaves_the_old_rows(store, data, monkeypatch):
    store.append("shown", M, {"i": 1})
    with monkeypatch.context() as m:
        _write_part_then_fail(m, KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            store.append("shown", M, {"i": 2})
    assert (mdir(data) / "shown.jsonl").read_bytes() == b'{"i": 1}\n'
    assert store.append("shown", M, {"i": 3}) == "ok", "the lock was let go"


# ---------------------------------------------------------------- behaviours the code has, pinned

KEPT = {
    "write": ("recall", "recall.json", lambda s: s.write("recall", M, {"a": 1})),
    "update": ("recall", "recall.json", lambda s: s.update("recall", M, lambda v: {"a": 1})),
    "append": ("shown", "shown.jsonl", lambda s: s.append("shown", M, {"i": 1})),
}


def _plant(data, fname, blob):
    d = mdir(data)
    d.mkdir(parents=True)
    (d / fname).write_bytes(blob)
    return d


@pytest.mark.parametrize("call", KEPT)
def test_nothing_is_replaced_when_the_bad_bytes_cannot_be_read_again(store, data, monkeypatch, call):
    name, fname, do = KEPT[call]
    d = _plant(data, fname, b"junk\n")
    real = engram_state._set_aside
    reached = []

    def no_read(fd, n):
        raise OSError(errno.EIO, "no read")

    def set_aside_that_cannot_read(folder_fd, entry):
        reached.append(1)
        with monkeypatch.context() as m:
            m.setattr(os, "read", no_read)
            return real(folder_fd, entry)

    monkeypatch.setattr(engram_state, "_set_aside", set_aside_that_cannot_read)
    with pytest.raises(StateNotWritten) as e:
        do(store)
    assert reached == [1]
    assert e.value.status == "unreadable"
    assert (d / fname).read_bytes() == b"junk\n"
    assert not (d / (name + ".corrupt")).exists()


@pytest.mark.parametrize("name, mind, folder", [
    ("seat-log", SEAT, "state/seat"), ("strict-rows", M, "state/minds/s1/main"),
], ids=["seat, by default", "mind, by its entry"])
def test_c5b_append_refuses_a_corrupt_file_of_a_refusing_state(store, data, capsys, name, mind, folder):
    p = data / folder / (name + ".jsonl")
    p.parent.mkdir(parents=True)
    p.write_bytes(b"junk\n")
    with pytest.raises(StateNotWritten) as e:
        store.append(name, mind, {"i": 1})
    assert e.value.status == "corrupt"
    assert store.append(name, mind, {"i": 1}, best_effort=True) == "corrupt"
    assert p.read_bytes() == b"junk\n"
    assert not (p.parent / (name + ".corrupt")).exists()
    assert stderr_lines(capsys) == ["[engram state] %s: corrupt" % name] * 2


@pytest.mark.parametrize("call", KEPT)
def test_c5b_a_write_that_sets_aside_says_corrupt_once(store, data, capsys, call):
    name, fname, do = KEPT[call]
    _plant(data, fname, b"junk\n")
    assert do(store) == "ok"
    assert stderr_lines(capsys) == ["[engram state] %s: corrupt" % name]


def test_a_seat_folder_without_the_seat_file_gives_nothing_to_copy(store, data):
    (data / "state" / "seat").mkdir(parents=True)
    r = store.read("pins", M)
    assert (r.status, r.value) == ("missing", {}), "not a copy"
    assert json.loads((mdir(data) / "pins.json").read_text()) == {}
    seen = []
    assert store.update("pins", Mind("s2"), lambda v: seen.append(v) or {"a": 1}) == "ok"
    assert seen == [{}]


def test_an_empty_seat_value_is_a_value_to_copy(store):
    store.write("seat-pins", SEAT, {})
    r = store.read("pins", M)
    assert (r.status, r.value) == ("ok", {}), "a copy, not a first run"


def test_an_emptied_mind_value_does_not_copy_the_seat_again(store):
    store.write("seat-pins", SEAT, {"pins": [1]})
    store.write("pins", M, {})
    seen = []
    assert store.update("pins", M, lambda v: seen.append(v) or {"a": 1}) == "ok"
    assert seen == [{}]


def test_one_good_row_among_bad_ones_is_not_corrupt_to_an_append(store, data, capsys):
    blob = b'junk\njunk\n{"i": 1}\njunk\n'
    d = _plant(data, "shown.jsonl", blob)
    assert store.append("shown", M, {"i": 2}) == "ok"
    assert (d / "shown.jsonl").read_bytes() == blob + b'{"i": 2}\n'
    assert not (d / "shown.corrupt").exists()
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("exc", [RuntimeError, ValueError, KeyError, OSError])
@pytest.mark.parametrize("blob", [None, b"bad"], ids=["missing", "corrupt"])
def test_a_failed_rebuild_gives_no_value_and_writes_nothing(data, blob, exc):
    def no_rebuild(store, mind):
        raise exc("cannot rebuild")

    s = StateStore(data, states=STATES, rebuilders={"from_test": no_rebuild})
    p = mdir(data) / "rebuilt.json"
    if blob is not None:
        _plant(data, "rebuilt.json", blob)
        assert s.read("rebuilt", M).status == "corrupt"
    else:
        r = s.read("rebuilt", M)
        assert r.status == "unreadable"
        with pytest.raises(NoValue):
            r.value
    ran = []
    with pytest.raises(StateNotWritten) as e:
        s.update("rebuilt", M, lambda v: ran.append(v) or {"n": 1})
    assert e.value.status == "unreadable"
    assert ran == []
    assert (p.read_bytes() if p.exists() else None) == blob
    assert not (mdir(data) / "rebuilt.corrupt").exists()


def test_update_on_a_missing_file_begins_from_the_rebuild(store):
    assert store.update("rebuilt", M, lambda v: {"seen": v}) == "ok"
    assert store.read("rebuilt", M).value == {"seen": {"n": 42}}


def test_append_to_a_new_mind_copies_the_seat_rows_first(data):
    s = StateStore(data, states=ROWS_COPY)
    s.write("seat-log", SEAT, [{"i": 0}, {"i": 1}])
    assert s.append("log", M, {"i": 2}) == "ok"
    assert s.read("log", M).value == [{"i": 0}, {"i": 1}, {"i": 2}]


def test_update_on_a_corrupt_file_does_not_begin_from_the_seat_value(store, data):
    store.write("seat-pins", SEAT, {"pins": [1]})
    _plant(data, "pins.json", b"bad")
    seen = []
    assert store.update("pins", M, lambda v: seen.append(v) or {"a": 1}) == "ok"
    assert seen == [{}]


# ---------------------------------------------------------------- S5: the session lock

def sdir(data, sid="s1"):
    return data / "state" / "minds" / sid


@contextlib.contextmanager
def held_session(data, sid="s1"):
    """The exclusive lock a cleanup would take, held on the session folder's own descriptor."""
    path = sdir(data, sid)
    path.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def session_is_free(data, sid="s1"):
    """Could a cleanup take its lock now?"""
    try:
        with held_session(data, sid):
            return True
    except BlockingIOError:
        return False


def _fd_count():
    return len(os.listdir("/dev/fd"))


# Every path that changes something. `first-read` and `append-update` need a seat value.
CHANGING = {
    "write": lambda s: s.write("recall", M, {"a": 2}, best_effort=True),
    "update": lambda s: s.update("recall", M, lambda v: {"a": 2}, best_effort=True),
    "append": lambda s: s.append("shown", M, {"i": 2}, best_effort=True),
    "append-update": lambda s: s.append("log", M, {"i": 2}, best_effort=True),
    "first-read": lambda s: s.read("pins", M).status,
}
SESSION_STATES = STATES + ROWS_COPY


def _ready_store(data):
    s = StateStore(data, states=SESSION_STATES, rebuilders=REBUILDERS)
    s.write("seat-pins", SEAT, {"pins": [1]})
    s.write("seat-log", SEAT, [{"i": 0}])
    return s


@pytest.mark.parametrize("leaf", ["there", "absent"])
@pytest.mark.parametrize("call", CHANGING)
def test_session_lock_held_by_another_gives_busy_and_changes_nothing(data, capsys, monkeypatch, call, leaf):
    s = _ready_store(data)
    if leaf == "there":
        s.write("recall", M, {"a": 1})
        s.append("shown", M, {"i": 1})
    with held_session(data):
        before = listing(data)
        capsys.readouterr()

        def no_wait(seconds):
            raise AssertionError("the default is not to wait")

        monkeypatch.setattr(engram_state, "time", SimpleNamespace(monotonic=time.monotonic, sleep=no_wait))
        assert CHANGING[call](s) == "busy"
        assert listing(data) == before
    if call != "first-read":  # a read reports its status, as it does for a held state lock
        assert stderr_lines(capsys) == []


def test_session_lock_held_by_another_raises_busy(store, data):
    with held_session(data):
        with pytest.raises(StateNotWritten) as e:
            store.write("recall", M, {"a": 1})
    assert e.value.status == "busy"


def test_on_compact_against_a_held_session_lock_names_every_state_and_clears_none(store, data, capsys):
    store.write("recall", M, {"a": 1})
    store.append("shown", M, {"a": 1})
    store.write("third", M, {"a": 1})
    capsys.readouterr()
    with held_session(data):
        before = listing(data)
        start = time.monotonic()
        got = store.on_compact(M)
        took = time.monotonic() - start
        assert listing(data) == before
    assert got == {"recall": "busy", "shown": "busy", "third": "busy"}
    assert 0.8 < took < 3
    assert stderr_lines(capsys) == ["[engram state] %s: busy" % n for n in ("recall", "shown", "third")]


def test_on_compact_clears_when_the_session_lock_becomes_free_in_time(store, data, monkeypatch):
    store.write("recall", M, {"a": 1})
    waited = []
    with held_session(data) as fd:
        def let_go(seconds):
            waited.append(seconds)
            fcntl.flock(fd, fcntl.LOCK_UN)

        monkeypatch.setattr(engram_state, "time", SimpleNamespace(monotonic=time.monotonic, sleep=let_go))
        assert store.on_compact(M) == {"recall": "ok", "shown": "missing", "third": "missing"}
    assert len(waited) == 1


def test_on_compact_has_one_deadline_for_the_session_and_the_state_locks(store, data, monkeypatch):
    store.write("recall", M, {"a": 1})
    now = [0.0]
    with held_session(data) as fd, Holder(mdir(data) / "recall.lock"):
        def tick(seconds):
            now[0] += 0.6
            if now[0] > 0.5:
                fcntl.flock(fd, fcntl.LOCK_UN)

        monkeypatch.setattr(engram_state, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=tick))
        assert store.on_compact(M)["recall"] == "busy"
    assert now[0] == pytest.approx(1.2), "one second for the whole call, not one for each lock"


def test_on_compact_takes_the_session_lock_once(store, data, monkeypatch):
    for name in ("recall", "third"):
        store.write(name, M, {})
    real = fcntl.flock
    shared = []

    def flock(fd, op):
        real(fd, op)
        if op & fcntl.LOCK_SH:
            shared.append(1)

    monkeypatch.setattr(fcntl, "flock", flock)
    assert store.on_compact(M)["third"] == "ok"
    assert len(shared) == 1


@pytest.mark.parametrize("path", ["write", "update", "append", "append-update", "first-read", "on_compact"])
def test_the_session_lock_is_held_during_the_operation(data, monkeypatch, path):
    s = _ready_store(data)
    s.write("recall", M, {"a": 1})
    free = []

    def probe_then(real):
        def wrapped(*args, **kw):
            free.append(session_is_free(data))
            return real(*args, **kw)
        return wrapped

    with monkeypatch.context() as m:
        if path == "write":
            m.setattr(engram_state, "atomic_write_text", probe_then(engram_state.atomic_write_text))
            s.write("recall", M, {"a": 2})
        elif path == "update":
            s.update("recall", M, lambda v: free.append(session_is_free(data)) or v)
        elif path == "append":
            m.setattr(os, "write", probe_then(os.write))
            s.append("shown", M, {"i": 1})
        elif path == "append-update":
            m.setattr(engram_state, "atomic_write_text", probe_then(engram_state.atomic_write_text))
            s.append("log", M, {"i": 1})
        elif path == "first-read":
            m.setattr(engram_state, "atomic_write_text", probe_then(engram_state.atomic_write_text))
            s.read("pins", M)
        else:
            m.setattr(os, "unlink", probe_then(os.unlink))
            assert s.on_compact(M)["recall"] == "ok"
    assert free and not any(free)
    assert session_is_free(data), "let go after the call"


def _at_the_session_lock(monkeypatch, action, times=1):
    """Run `action` after the session folder is opened and before it is locked. Returns the calls."""
    real = fcntl.flock
    calls = []

    def flock(fd, op):
        if op & fcntl.LOCK_SH:
            calls.append(1)
            if len(calls) <= times:
                action()
        real(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    return calls


REMOVE = "import shutil, sys\nshutil.rmtree(sys.argv[1])\n"
REMOVE_AND_MAKE = "import os, shutil, sys\nshutil.rmtree(sys.argv[1])\nos.mkdir(sys.argv[1], 0o700)\n"
MOVE_AND_MAKE = "import os, sys\nos.rename(sys.argv[1], sys.argv[2])\nos.mkdir(sys.argv[1], 0o700)\n"


def _other_process(code, *args):
    proc = child(code, *args)
    proc.communicate(timeout=30)
    assert proc.returncode == 0


@pytest.mark.parametrize("code", [REMOVE, REMOVE_AND_MAKE, MOVE_AND_MAKE],
                         ids=["removed", "made-again", "moved-and-made-again"])
@pytest.mark.parametrize("call", ["write", "update", "append"])
def test_a_session_folder_replaced_before_the_lock_is_seen_at_the_tie(data, tmp_path, monkeypatch, call, code):
    s = _ready_store(data)
    s.write("recall", M, {"a": 1})
    old = tmp_path / "old"
    calls = _at_the_session_lock(monkeypatch, lambda: _other_process(code, sdir(data), old))
    assert CHANGING[call](s) == "ok"
    assert len(calls) == 2
    name = "shown.jsonl" if call == "append" else "recall.json"
    assert b"2" in (mdir(data) / name).read_bytes(), "the value is in the folder at the name"
    if old.exists():
        assert (old / "main" / "recall.json").read_text() == '{"a": 1}'
        assert not (old / "main" / "shown.jsonl").exists()


def test_a_link_to_the_held_folder_is_not_its_name(store, data, tmp_path, monkeypatch):
    store.write("recall", M, {"a": 1})
    old = tmp_path / "old"

    def move_and_link():
        os.rename(sdir(data), old)
        os.symlink(old, sdir(data))

    _at_the_session_lock(monkeypatch, move_and_link)
    assert store.write("recall", M, {"a": 2}, best_effort=True) == "unreadable"
    assert (old / "main" / "recall.json").read_text() == '{"a": 1}'


def test_on_compact_clears_below_the_folder_it_holds(store, data, tmp_path, monkeypatch):
    """A folder that takes the name after the tie is not locked, so nothing in it is cleared."""
    store.write("recall", M, {"a": 1})
    new = tmp_path / "new"
    real = engram_state._still_named

    def then_replace(*args):
        same = real(*args)
        shutil.copytree(sdir(data), new)
        os.rename(sdir(data), tmp_path / "held")
        os.rename(new, sdir(data))
        return same

    monkeypatch.setattr(engram_state, "_still_named", then_replace)
    assert store.on_compact(M)["recall"] == "ok"
    assert not (tmp_path / "held" / "main" / "recall.json").exists()
    assert (mdir(data) / "recall.json").exists()


def test_a_session_folder_removed_before_it_is_opened_is_made_again(store, data, monkeypatch):
    """Removed between the mkdir and the open: there is no descriptor to compare yet."""
    real = engram_state._open_folder
    calls = []

    def open_folder(parent_fd, name, create):
        if name == "s1":
            calls.append(1)
            if len(calls) == 1:
                raise FileNotFoundError(errno.ENOENT, "gone")
        return real(parent_fd, name, create)

    monkeypatch.setattr(engram_state, "_open_folder", open_folder)
    assert store.write("recall", M, {"a": 1}) == "ok"
    assert len(calls) == 2


@pytest.mark.parametrize("call", CHANGING)
def test_a_session_folder_replaced_twice_gives_busy(data, monkeypatch, capsys, call):
    s = _ready_store(data)
    s.write("recall", M, {"a": 1})
    capsys.readouterr()
    calls = _at_the_session_lock(monkeypatch, lambda: shutil.rmtree(sdir(data)), times=99)
    before = _fd_count()
    assert CHANGING[call](s) == "busy"
    assert len(calls) == 2
    assert _fd_count() == before
    if call != "first-read":
        assert stderr_lines(capsys) == []


@pytest.mark.parametrize("how", ["removed", "moved"])
def test_on_compact_with_the_folder_gone_at_the_tie_says_missing(store, data, tmp_path, monkeypatch, how):
    store.write("recall", M, {"a": 1})
    old = tmp_path / "old"
    gone = {"removed": lambda: shutil.rmtree(sdir(data)), "moved": lambda: os.rename(sdir(data), old)}
    _at_the_session_lock(monkeypatch, gone[how])
    assert store.on_compact(M) == {"recall": "missing", "shown": "missing", "third": "missing"}
    assert not sdir(data).exists()
    if how == "moved":
        assert (old / "main" / "recall.json").exists(), "nothing is cleared in a folder that lost its name"


def test_on_compact_with_the_folder_replaced_twice_says_busy(store, data, tmp_path, monkeypatch):
    store.write("recall", M, {"a": 1})
    moved = []

    def replace():
        moved.append(1)
        os.rename(sdir(data), tmp_path / ("old%d" % len(moved)))
        sdir(data).mkdir(mode=0o700)

    _at_the_session_lock(monkeypatch, replace, times=99)
    assert set(store.on_compact(M).values()) == {"busy"}
    assert len(moved) == 2


def test_on_compact_with_no_leaf_makes_no_leaf(store, data):
    sdir(data).mkdir(parents=True)
    assert set(store.on_compact(M).values()) == {"missing"}
    assert os.listdir(sdir(data)) == []


def test_two_updates_of_one_state_at_once_lose_nothing(store):
    """The second writer arrives while the first is between its read and its write."""
    second = []

    def first(v):
        second.append(store.update("counter", M, lambda w: {"n": w.get("n", 0) + 1}, best_effort=True))
        return {"n": v.get("n", 0) + 1}

    assert store.update("counter", M, first) == "ok"
    assert second == ["busy"], "the state's own lock keeps the second writer out"
    assert store.read("counter", M).value == {"n": 1}


HOLD_DIR = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a lock leaked by a test fails here at once
print("held", flush=True)
sys.stdin.read()
"""


@contextlib.contextmanager
def dir_holder(path):
    """Another process that holds a folder's exclusive lock until the block ends."""
    proc = child(HOLD_DIR, path)
    try:
        assert proc.stdout.readline().strip() == "held"
        yield proc
    finally:
        proc.kill()
        proc.wait()


def test_a_plain_read_works_under_an_exclusive_session_lock(store, data):
    store.write("recall", M, {"a": 1})
    with dir_holder(sdir(data)):
        r = store.read("recall", M)
        assert (r.status, r.value) == ("ok", {"a": 1})
        assert store.read("counter", M).status == "missing"


def test_seat_state_takes_no_folder_lock(store, data, monkeypatch):
    real = fcntl.flock
    folders = []

    def flock(fd, op):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            folders.append(op)
        real(fd, op)

    with held_session(data):
        monkeypatch.setattr(fcntl, "flock", flock)
        assert store.write("seat-pins", SEAT, {"a": 1}) == "ok"
        assert store.update("seat-pins", SEAT, lambda v: v) == "ok"
        assert store.append("seat-log", SEAT, {"i": 1}) == "ok"
        assert folders == []


HOLD_UPDATE = """
import sys
import engram_state
s = engram_state.StateStore(sys.argv[1], states=[{"name": "counter", "scope": "mind",
    "about": "t", "writers": [], "shape": "json", "where": "state/", "grows": "fixed",
    "sensitive": True}])
def wait(v):
    print("inside", flush=True)
    sys.stdin.read()
    return {"n": 1}
print(s.update("counter", engram_state.Mind("s1"), wait, best_effort=True), flush=True)
"""


def test_two_writers_of_two_states_of_one_session_both_succeed(store, data):
    proc = child(HOLD_UPDATE, data)
    try:
        assert proc.stdout.readline().strip() == "inside"
        assert store.write("recall", M, {"a": 1}, best_effort=True) == "ok"
        out, _ = proc.communicate(timeout=30)
    finally:
        proc.kill()
        proc.wait()
    assert out.strip() == "ok"


def test_the_update_function_may_call_another_state_of_the_same_mind(store):
    inner = []

    def fn(v):
        inner.append(store.write("counter", M, {"n": 1}, best_effort=True))
        inner.append(store.update("third", M, lambda w: {"n": 2}, best_effort=True))
        inner.append(store.read("pins", M).status)
        return {"a": 1}

    assert store.update("recall", M, fn) == "ok"
    assert inner == ["ok", "ok", "missing"]


class _Boom(Exception):
    pass


def _boom(v):
    raise _Boom()


@pytest.mark.parametrize("outcome", ["success", "busy-session", "busy-state", "mismatch", "mismatch-twice"])
@pytest.mark.parametrize("call", list(CHANGING) + ["on_compact"])
def test_no_descriptor_is_left_open(data, monkeypatch, call, outcome):
    s = _ready_store(data)
    s.write("recall", M, {"a": 1})
    run = CHANGING.get(call, lambda store: store.on_compact(M))
    lock = {"write": "recall", "update": "recall", "append": "shown", "append-update": "log",
            "first-read": "pins", "on_compact": "recall"}[call]
    guard = contextlib.nullcontext()
    if outcome == "busy-session":
        guard = held_session(data)
    elif outcome == "busy-state":
        guard = Holder(mdir(data) / (lock + ".lock"))
    elif outcome.startswith("mismatch"):
        _at_the_session_lock(monkeypatch, lambda: shutil.rmtree(sdir(data)),
                             times=1 if outcome == "mismatch" else 99)
    with guard:
        before = _fd_count()
        run(s)
        assert _fd_count() == before


def test_no_descriptor_is_left_open_when_the_update_function_raises(store, data):
    before = _fd_count()
    with pytest.raises(_Boom):
        store.update("recall", M, _boom)
    assert _fd_count() == before
    assert session_is_free(data)


def test_the_session_descriptor_is_not_inherited(store, monkeypatch):
    real = fcntl.flock
    session = []

    def flock(fd, op):
        if op & fcntl.LOCK_SH:
            session.append(fd)
        real(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    seen = []
    store.update("recall", M, lambda v: seen.append(os.get_inheritable(session[-1])) or v)
    assert seen == [False]


@pytest.mark.parametrize("call", list(CHANGING) + ["on_compact"])
def test_a_session_lock_that_fails_is_unreadable(data, monkeypatch, capsys, call):
    s = _ready_store(data)
    s.write("recall", M, {"a": 1})
    real = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_SH:
            raise OSError(errno.ENOLCK, "no locks")
        real(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    before, count = listing(data), _fd_count()
    capsys.readouterr()
    if call == "on_compact":
        assert set(s.on_compact(M).values()) == {"unreadable"}
        assert [line.endswith(": unreadable (ENOLCK)") for line in stderr_lines(capsys)] == [True] * 3
    else:
        assert CHANGING[call](s) == "unreadable"
        assert "(ENOLCK)" in stderr_lines(capsys)[0]
    assert listing(data) == before and _fd_count() == count


def test_every_open_in_the_module_closes_on_exec():
    opens = list(_calls(ast.parse(MODULE.read_text(encoding="utf-8")), "os.open"))
    assert opens
    for c in opens:
        assert "O_CLOEXEC" in ast.unparse(c.args[1]), ast.unparse(c)


# ---------------------------------------------------------------- the session lock's known limit

FORK_LIMIT = ("a child made by fork without starting a new program shares the locks held at that moment "
              "(see the docstring of engram_state.py)")


FORKING_MODULES = ("os", "posix", "pty")


def _fork_uses(source):
    """(line, what) for each way the source forks without starting a new program."""
    tree = ast.parse(source)
    os_names = set(FORKING_MODULES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            os_names |= {a.asname for a in node.names if a.name in FORKING_MODULES and a.asname}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in ("fork", "forkpty"):
            if isinstance(node.value, ast.Name) and node.value.id in os_names:
                found.append((node.lineno, node.value.id + "." + node.attr))
        elif isinstance(node, ast.Attribute) and node.attr.startswith("Forking"):  # of socketserver
            found.append((node.lineno, node.attr))
        elif isinstance(node, ast.Import):
            found += [(node.lineno, "import " + a.name) for a in node.names
                      if a.name.split(".")[0] == "multiprocessing"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module.split(".")[0] == "multiprocessing":
                found.append((node.lineno, "from " + node.module))
            elif node.module in FORKING_MODULES:
                found += [(node.lineno, "from %s import %s" % (node.module, a.name)) for a in node.names
                          if a.name in ("fork", "forkpty")]
            elif node.module == "socketserver":
                found += [(node.lineno, a.name) for a in node.names if a.name.startswith("Forking")]
    return found


def test_source_guard_nothing_forks_without_a_new_program():
    files = sorted(SRC.rglob("*.py"))
    assert MODULE in files and len(files) > 50
    bad = ["%s:%d %s" % (p.relative_to(REPO), line, what)
           for p in files for line, what in _fork_uses(p.read_text(encoding="utf-8"))]
    assert not bad, "%s: %s" % (FORK_LIMIT, bad)


@pytest.mark.parametrize("source", [
    "import os\nos.fork()\n",
    "import os\npid, fd = os.forkpty()\n",
    "import os as o\no.fork()\n",
    "import os\nrun = os.fork\n",
    "from os import fork\n",
    "from os import forkpty\n",
    "from os import fork as spawn\n",
    "from os import path, forkpty as spawn\n",
    "import posix\nposix.fork()\n",
    "import posix as p\np.fork()\n",
    "from posix import fork\n",
    "import pty\npty.fork()\n",
    "from pty import fork\n",
    "import socketserver\nclass S(socketserver.ForkingMixIn):\n    pass\n",
    "import socketserver\nsocketserver.ForkingTCPServer(a, b)\n",
    "from socketserver import ForkingTCPServer\n",
    "import multiprocessing\n",
    "import sys, multiprocessing as mp\n",
    "import multiprocessing.pool\n",
    "from multiprocessing import Process\n",
    "from multiprocessing.pool import ThreadPool\n",
    "def f():\n    import multiprocessing\n",
])
def test_the_fork_guard_reports_each_form(source):
    assert len(_fork_uses(source)) == 1


def test_the_fork_guard_ignores_text():
    assert _fork_uses('# os.fork() and import multiprocessing\n'
                      'x = "os.forkpty() from os import fork"\n'
                      '"""import multiprocessing"""\n') == []


# ---------------------------------------------------------------- cleanup (S4, S5)

DAY = 86400
TP = "transcript-path"
SEEN = "cleanup-seen"
DATES = 7  # the counted dates after the first look; written out, so that the tests hold the number
NOTE = _entry(SEEN, scope="seat", max_bytes=1048576, on_corrupt="set_aside", sensitive=False)
CL_STATES = [
    _entry(TP),
    NOTE,
    _entry("recall", on_compact="clear"),
    _entry("shown", shape="rows"),
    _entry("pins", starts_from="seat-pins"),
    _entry("seat-pins", scope="seat"),
    _entry("old-mind", where="old-mind.json"),
]
HEX = "0123456789abcdef"


class World:
    """A data directory, a transcript file that is there, and one fixed clock. A run of cleanup starts at
    place 0, so that a test has a fixed order.

    `clean` is the run on the eighth date: it first runs cleanup on the seven dates before, in which
    nothing may be removed. An age given to `stamp` or `age` is the age at the first of those dates, so
    that a folder's limit is judged there as it was judged by one run before the dates were counted."""

    def __init__(self, tmp_path, states=CL_STATES):
        self.data = tmp_path / "data"
        self.data.mkdir(exist_ok=True)
        self.tmp = tmp_path
        self.store = StateStore(self.data, states=states)
        self.store._first = lambda count: 0
        self.now = time.time()
        self.first = self.now - DATES * DAY  # the clock of the first of the eight runs
        self.transcript = tmp_path / "transcript.jsonl"
        self.transcript.write_text("x")
        self.stamp(self.transcript, 1000)

    def stamp(self, path, days, seconds=0):
        t = self.first - days * DAY - seconds
        os.utime(path, (t, t), follow_symlinks=False)

    def age(self, sid="s1", days=1000, seconds=0):
        """Give the session folder and everything in it the same age."""
        top = sdir(self.data, sid)
        for base, dirs, files in os.walk(top):
            for n in dirs + files:
                self.stamp(os.path.join(base, n), days, seconds)
        self.stamp(top, days, seconds)

    def record(self, sid="s1", agent=None, path="there", raw=None):
        """One leaf with its transcript record. path None: a leaf with no record."""
        mind = Mind(sid, agent)
        leaf = mdir(self.data, sid, "main" if agent is None else "helper-" + agent)
        if path is None:
            self.store.write("recall", mind, {"a": 1})
        elif raw is not None:
            self.store.write("recall", mind, {"a": 1})
            (leaf / (TP + ".json")).write_bytes(raw)
        else:
            path = {"there": str(self.transcript), "gone": str(self.tmp / "nowhere")}.get(path, path)
            self.store.write(TP, mind, {"path": path})
        return leaf

    def once(self, start="zzzz", later=0, place=None):
        """One run of cleanup, `later` days after the clock of the eighth date."""
        usual = self.store._first
        if place is not None:
            self.store._first = lambda count: place
        try:
            return self.store.cleanup(start, now=self.now + later * DAY)
        finally:
            self.store._first = usual

    def seed(self, start="zzzz", later=0, place=None):
        """The runs on the seven dates before. Their lines are dropped."""
        for before in range(DATES, 0, -1):
            with contextlib.redirect_stderr(io.StringIO()):
                assert self.once(start, later - before, place) == 0, "removed before the eighth date"

    def clean(self, start="zzzz", later=0, place=None):
        self.seed(start, later, place)
        return self.once(start, later, place)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def the_line(capsys):
    lines = stderr_lines(capsys)
    assert len(lines) == 1, lines
    return lines[0]


@pytest.mark.parametrize("seconds, gone", [(-1, 0), (1, 1)])
def test_cl_transcript_there_the_session_needs_14_quiet_days(world, capsys, seconds, gone):
    world.record()
    world.age(days=14, seconds=seconds)
    assert world.clean() == gone
    assert sdir(world.data).exists() == (not gone)
    if gone:
        assert "removed a session folder: transcript unchanged, quiet 21 days" in the_line(capsys)
    else:
        assert stderr_lines(capsys) == []


@pytest.mark.parametrize("seconds, gone", [(-1, 0), (1, 1)])
def test_cl_transcript_there_it_needs_14_unchanged_days_too(world, capsys, seconds, gone):
    world.record()
    world.age(days=100)
    world.stamp(world.transcript, 14, seconds)
    assert world.clean() == gone
    assert sdir(world.data).exists() == (not gone)
    assert gone or stderr_lines(capsys) == []


@pytest.mark.parametrize("seconds, gone", [(-1, 0), (1, 1)])
def test_cl_transcript_gone_the_session_needs_90_quiet_days(world, capsys, seconds, gone):
    world.record(path="gone")
    world.age(days=90, seconds=seconds)
    assert world.clean() == gone
    assert sdir(world.data).exists() == (not gone)
    if gone:
        assert "removed a session folder: transcript gone, quiet 97 days" in the_line(capsys)
    else:
        assert stderr_lines(capsys) == []


def test_cl_the_records_of_a_young_folder_are_not_judged(world, capsys):
    """Under 14 quiet days nothing is said, also when the record could not be checked."""
    world.record(path="/" + "a" * 5000)
    world.age(days=14, seconds=-1)
    assert world.once(later=-DATES) == 0 and stderr_lines(capsys) == []  # one run, at the age given
    world.age(days=14, seconds=1)
    assert world.once(later=-DATES) == 0 and "transcript cannot be checked" in the_line(capsys)
    assert world.clean() == 0 and "transcript cannot be checked" in the_line(capsys)


def test_cl_a_transcript_newer_than_the_clock_keeps(world, capsys):
    world.record()
    world.age(days=400)
    world.stamp(world.transcript, -DATES - 1)
    assert world.clean() == 0
    assert "transcript newer than the clock" in the_line(capsys)


BIG = b'{"path": "/' + b"a" * 70000 + b'"}'
NINETY = {
    "missing": (dict(path=None), "no transcript record"),
    "enoent": (dict(path="gone"), "transcript gone"),
    "enotdir": (dict(path="ENOTDIR"), "transcript gone"),
    "corrupt": (dict(raw=b"{"), "transcript record corrupt"),
    "not-a-dict": (dict(raw=b"[1]"), "transcript record corrupt"),
    "too-large": (dict(raw=BIG), "transcript record corrupt"),
    "no-text": (dict(raw=b'{"path": 5}'), "transcript record corrupt"),
    "relative": (dict(path="some/file"), "transcript record corrupt"),
    "nul": (dict(path="/a\0b"), "transcript record corrupt"),
    "surrogate": (dict(path="/a\ud800"), "transcript record corrupt"),
}


@pytest.mark.parametrize("row", NINETY)
def test_cl_90_day_rows(world, capsys, row):
    kw, words = NINETY[row]
    if kw.get("path") == "ENOTDIR":
        kw = dict(path=str(world.transcript / "below-a-file"))
    world.record(**kw)
    world.age(days=89)
    capsys.readouterr()
    assert world.clean() == 0 and sdir(world.data).exists()
    assert stderr_lines(capsys) == []  # waiting is the ordinary case: a line each would be dozens at every start
    world.age(days=91)
    assert world.clean() == 1 and not sdir(world.data).exists()
    assert "removed a session folder: %s, quiet 98 days" % words in the_line(capsys)


def _stat_fails(monkeypatch, path, code):
    real = os.stat

    def fake(p, *a, **kw):
        if p == str(path):
            raise OSError(code, "planted")
        return real(p, *a, **kw)

    monkeypatch.setattr(os, "stat", fake)


def _load_says(monkeypatch, status):
    real = engram_state._load

    def fake(fd, entry, **kw):
        if entry["name"] == TP:
            raise engram_state._Status(status)
        return real(fd, entry, **kw)

    monkeypatch.setattr(engram_state, "_load", fake)


@pytest.mark.parametrize("row", ["EACCES", "EIO", "too-long", "hard-link", "linked-record", "busy"])
def test_cl_no_limit_rows(world, capsys, monkeypatch, row):
    words = "transcript cannot be checked" if row in ("EACCES", "EIO", "too-long") else "transcript record unreadable"
    leaf = world.record(path="/" + "a" * 5000 if row == "too-long" else "there")
    record = leaf / (TP + ".json")
    if row == "hard-link":
        os.link(record, world.tmp / "second-name")
    if row == "linked-record":
        os.rename(record, world.tmp / "moved")
        os.symlink(world.tmp / "moved", record)
    world.age(days=200)
    if row in ("EACCES", "EIO"):
        _stat_fails(monkeypatch, world.transcript, getattr(errno, row))
    if row == "busy":
        _load_says(monkeypatch, "busy")
    capsys.readouterr()
    assert world.clean() == 0 and record.is_symlink() == (row == "linked-record") and leaf.exists()
    assert words in the_line(capsys)


@pytest.mark.parametrize("main, helper", [("there", "gone"), ("gone", "there")])
def test_cl_one_leaf_in_a_90_day_case_makes_the_folder_wait(world, capsys, main, helper):
    world.record(path=main)
    world.record(agent="a1", path=helper)
    world.age(days=20)
    assert world.clean() == 0 and stderr_lines(capsys) == []
    world.age(days=91)
    assert world.clean() == 1
    assert "transcript gone, quiet 98 days" in the_line(capsys)


@pytest.mark.parametrize("kw, words", [(dict(path=None), "no transcript record"),
                                       (dict(raw=b"{"), "transcript record corrupt")], ids=["missing", "corrupt"])
def test_cl_a_leaf_without_a_usable_record_makes_the_folder_wait(world, capsys, kw, words):
    world.record()
    world.record(agent="a1", **kw)
    world.age(days=20)
    capsys.readouterr()
    assert world.clean() == 0 and stderr_lines(capsys) == []
    world.age(days=91)
    assert world.clean() == 1
    assert words in the_line(capsys)


@pytest.mark.parametrize("field", ["st_dev", "st_ino", "st_uid", "st_mode", "st_size", "st_mtime_ns"])
def test_cl_the_compare_before_a_removal_sees_every_field(field):
    """Device, owner and type cannot be changed by a test on a real file, so the compare is asked directly."""
    seen = dict(st_dev=1, st_ino=2, st_uid=3, st_mode=stat.S_IFREG | 0o600, st_size=4, st_mtime_ns=5)
    now = dict(seen, **{field: stat.S_IFLNK | 0o600 if field == "st_mode" else 9})
    assert engram_state._mark(SimpleNamespace(**now)) != engram_state._mark(SimpleNamespace(**seen))


def test_cl_a_live_transcript_keeps_a_folder_that_has_a_gone_one(world, capsys):
    world.record()
    world.record(agent="a1", path="gone")
    world.age(days=200)
    world.stamp(world.transcript, 1)
    assert world.clean() == 0 and stderr_lines(capsys) == []


@pytest.mark.parametrize("fresh", ["main", "helper"])
def test_cl_one_fresh_transcript_of_two_keeps_the_folder(world, capsys, fresh):
    """Both transcripts are there and only one is fresh. When that one is old too, the folder goes."""
    other = world.tmp / "other.jsonl"
    other.write_text("x")
    world.stamp(other, 1)
    world.record(path=str(other) if fresh == "main" else "there")
    world.record(agent="a1", path=str(other) if fresh == "helper" else "there")
    world.age(days=200)
    assert world.clean() == 0 and stderr_lines(capsys) == [] and sdir(world.data).exists()
    world.stamp(other, 15)
    assert world.clean() == 1 and not sdir(world.data).exists()


def test_cl_one_unclear_leaf_keeps_the_folder(world, capsys):
    world.record()
    world.record(agent="a1", path="/" + "a" * 5000)
    world.age(days=400)
    assert world.clean() == 0
    assert "transcript cannot be checked" in the_line(capsys)


@pytest.mark.parametrize("what", ["file", "leaf-folder", "session-folder"])
def test_cl_a_gone_transcript_with_one_young_entry_stays(world, what):
    leaf = world.record(path="gone")
    world.age(days=200)
    world.stamp({"file": leaf / (TP + ".lock"), "leaf-folder": leaf, "session-folder": leaf.parent}[what], 89)
    assert world.clean() == 0 and leaf.exists()


def test_cl_a_gone_transcript_and_an_unknown_file_stays(world, capsys):
    leaf = world.record(path="gone")
    (leaf / "notes").write_text("x")
    world.age(days=200)
    assert world.clean() == 0 and leaf.exists()
    assert "unknown file or folder" in the_line(capsys)


def test_cl_a_session_folder_with_no_leaf_waits_90_days(world, capsys):
    sdir(world.data).mkdir(parents=True)
    world.age(days=89)
    assert world.clean() == 0 and stderr_lines(capsys) == []
    world.age(days=91)
    assert world.clean() == 1


def test_cl_a_mind_that_only_reads_stays(world):
    world.record()
    world.age(days=60)
    world.stamp(world.transcript, 0)
    assert world.clean() == 0 and sdir(world.data).exists()


NO_LIMIT = {
    "bad-session-name": "bad name",
    "linked-session": "a link in place of a folder",
    "file-for-session": "unknown file or folder",
    "linked-leaf": "a link in place of a folder",
    "session-owner": "another owner",
    "leaf-owner": "another owner",
    "file-owner": "another owner",
    "unknown-file": "unknown file or folder",
    "undeclared-temp": "unknown file or folder",
    "unknown-leaf": "unknown file or folder",
    "bad-helper-name": "unknown file or folder",
    "temp-with-a-tail": "unknown file or folder",
    "temp-with-a-head": "unknown file or folder",
    "temp-15-hex": "unknown file or folder",
    "file-for-leaf": "unknown file or folder",
    "subfolder": "not a file",
    "fifo": "not a file",
    "list-error": "cannot be read (EIO)",
    "newer-than-clock": "newer than the clock",
}


def _not_ours(monkeypatch, path):
    ino = os.lstat(path).st_ino
    real = engram_state._ours
    monkeypatch.setattr(engram_state, "_ours", lambda st: st.st_ino != ino and real(st))


def _listing_fails(monkeypatch, path):
    ino = os.lstat(path).st_ino
    real = engram_state._entries

    def fake(fd):
        if os.fstat(fd).st_ino == ino:
            raise OSError(errno.EIO, "planted")
        return real(fd)

    monkeypatch.setattr(engram_state, "_entries", fake)


@pytest.mark.parametrize("case", NO_LIMIT)
def test_cl_kept_with_no_time_limit(world, capsys, monkeypatch, case):
    sid = "Bad.Name" if case == "bad-session-name" else "s1"
    leaf = world.record(path="gone")
    top = sdir(world.data)
    outside = world.tmp / "outside"
    if case == "bad-session-name":
        os.rename(top, sdir(world.data, sid))
        top = sdir(world.data, sid)
    elif case == "linked-session":
        os.rename(top, outside)
        os.symlink(outside, top)
    elif case == "file-for-session":
        os.rename(top, outside)
        top.write_text("x")
    elif case == "linked-leaf":
        os.rename(leaf, outside)
        os.symlink(outside, leaf)
    elif case == "unknown-file":
        (leaf / "notes").write_text("x")
    elif case == "undeclared-temp":
        (leaf / ("other.json.%s.tmp" % HEX)).write_text("x")
    elif case == "unknown-leaf":
        (top / "extra").mkdir()
    elif case == "bad-helper-name":
        (top / "helper-Bad.Name").mkdir()
    elif case == "temp-with-a-tail":
        (leaf / ("recall.json.%s.tmp.bak" % HEX)).write_text("x")
    elif case == "temp-with-a-head":
        (leaf / ("x.recall.json.%s.tmp" % HEX)).write_text("x")
    elif case == "temp-15-hex":
        (leaf / ("recall.json.%s.tmp" % HEX[:15])).write_text("x")
    elif case == "file-for-leaf":
        (top / "helper-a1").write_text("x")
    elif case == "subfolder":
        (leaf / "recall.json").mkdir()
    elif case == "fifo":
        os.mkfifo(leaf / "recall.json")
    if top.is_dir() and not top.is_symlink():
        world.age(sid, days=400)
    else:
        world.stamp(top, 400)
    if case == "newer-than-clock":
        world.stamp(leaf / (TP + ".lock"), -DATES - 1)
    if case.endswith("-owner"):
        _not_ours(monkeypatch, {"session-owner": top, "leaf-owner": leaf, "file-owner": leaf / (TP + ".lock")}[case])
    if case == "list-error":
        _listing_fails(monkeypatch, leaf)
    minds = world.data / "state" / "minds"
    before = listing(minds)
    capsys.readouterr()
    assert world.clean() == 0
    assert listing(minds) == before
    assert NO_LIMIT[case] in the_line(capsys)


def test_cl_now_earlier_than_a_file_keeps(world, capsys):
    world.record(path="gone")
    world.age(days=100)
    assert world.clean(later=-101 - DATES) == 0
    assert "newer than the clock" in the_line(capsys)


KILLED_AT_REPLACE = """
import os, signal, sys
import engram_state
def die(*a, **k):
    os.kill(os.getpid(), signal.SIGKILL)
os.replace = die
entry = {"name": "recall", "scope": "mind", "about": "t", "writers": [], "shape": "json",
         "where": "state/", "grows": "fixed", "sensitive": True}
engram_state.StateStore(sys.argv[1], states=[entry]).write("recall", engram_state.Mind("s1"), {"new": 2})
"""


@pytest.mark.parametrize("kind", ["data", "corrupt"])
def test_cl_a_folder_with_only_a_left_over_temp_file_goes(world, kind):
    leaf = mdir(world.data)
    if kind == "corrupt":
        world.store.write("recall", M, {"a": 1})
        (leaf / "recall.json").write_text("{")
    proc = child(KILLED_AT_REPLACE, world.data)
    proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    temps = [n for n in os.listdir(leaf) if n.endswith(".tmp")]
    assert len(temps) == 1 and temps[0].startswith("recall.json." if kind == "data" else "recall.corrupt.")
    for n in set(os.listdir(leaf)) - set(temps):
        os.unlink(leaf / n)
    world.age(days=91)
    assert world.clean() == 1 and not sdir(world.data).exists()


def test_cl_every_known_name_of_a_state_goes(world):
    leaf = world.record()
    for n in ("shown.jsonl", "shown.lock", "shown.corrupt", "shown.jsonl.%s.tmp" % HEX,
              "shown.corrupt.%s.tmp" % HEX, TP + ".corrupt"):
        (leaf / n).write_text("x")
    world.age(days=15)
    assert world.clean() == 1


def test_cl_a_link_named_like_a_declared_file_is_removed_not_its_target(world):
    leaf = world.record()
    target = world.tmp / "target"
    target.write_text("kept")
    os.symlink(target, leaf / "recall.json")
    world.age(days=15)
    world.stamp(target, -5)  # the link's own time counts, not this one
    assert world.clean() == 1
    assert target.read_text() == "kept" and not sdir(world.data).exists()


def test_cl_a_young_link_keeps(world):
    leaf = world.record()
    os.symlink(world.transcript, leaf / "recall.json")
    world.age(days=15)
    os.utime(leaf / "recall.json", (world.now, world.now), follow_symlinks=False)
    world.stamp(leaf, 15)
    assert world.clean() == 0


def _after_the_scan(world, monkeypatch, action):
    monkeypatch.setattr(world.store, "_after_scan", action)


def _same_times(path, change):
    st = os.lstat(path)
    change()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


@pytest.mark.parametrize("change", ["changed", "new-file", "new-helper", "other-inode", "other-size"])
def test_cl_a_change_after_the_scan_stops_the_removal(world, capsys, monkeypatch, change):
    leaf = world.record()
    f = leaf / "recall.json"
    f.write_text("aaaa")
    world.age(days=20)

    def replace():
        (world.tmp / "new").write_text("bbbb")
        os.replace(world.tmp / "new", f)

    act = {
        "changed": lambda: os.utime(f, (world.now, world.now)),
        "new-file": lambda: (leaf / "shown.jsonl").write_text("x"),
        "new-helper": lambda: (leaf.parent / "helper-a1").mkdir(),
        "other-inode": lambda: _same_times(f, replace),
        "other-size": lambda: _same_times(f, lambda: f.write_text("aaaaaaaa")),
    }[change]
    _after_the_scan(world, monkeypatch, lambda: act())
    assert world.clean() == 0
    # the changed file is the first in name order, so nothing is gone yet
    assert f.exists() and (leaf / (TP + ".json")).exists() and (leaf / (TP + ".lock")).exists()
    assert "kept a session folder, changed since the scan" in the_line(capsys)


@pytest.mark.parametrize("k", [0, 1, 2])
def test_cl_stopped_after_k_files_says_so(world, capsys, monkeypatch, k):
    leaf = world.record()
    world.store.write("recall", M, {"a": 1})
    world.age(days=20)
    seen = []

    def before(fd, name):
        seen.append(name)
        if len(seen) > k:
            raise OSError(errno.EPERM, "planted")

    monkeypatch.setattr(world.store, "_before_unlink", before)
    assert world.clean() == 0
    assert len(os.listdir(leaf)) == 4 - k
    line = the_line(capsys)
    if k:
        assert "partly removed a session folder, %d files gone" % k in line and "kept" not in line
    else:
        assert "kept a session folder, cannot be removed (EPERM)" in line


def test_cl_a_folder_that_cannot_be_removed_at_the_end_is_partly_removed(world, capsys, monkeypatch):
    world.record()
    world.age(days=20)

    def rmdir(*a, **kw):
        raise OSError(errno.EBUSY, "planted")

    monkeypatch.setattr(os, "rmdir", rmdir)
    assert world.clean() == 0
    assert "partly removed a session folder, 2 files gone" in the_line(capsys)


def test_cl_a_removed_leaf_folder_counts_as_partly_removed(world, capsys, monkeypatch):
    """The empty helper folder is first in name order: it goes, then the first file of main stops the run."""
    world.record()
    (sdir(world.data) / "helper-a1").mkdir()
    world.age(days=100)

    def before(fd, name):
        raise OSError(errno.EPERM, "planted")

    monkeypatch.setattr(world.store, "_before_unlink", before)
    assert world.clean() == 0
    assert os.listdir(sdir(world.data)) == ["main"]
    line = the_line(capsys)
    assert "partly removed a session folder, 0 files gone" in line and "kept" not in line


@pytest.mark.parametrize("level", ["state", "state/minds"])
def test_cl_a_link_above_the_session_folders_removes_nothing(world, capsys, level):
    world.record(path="gone")
    world.age(days=400)
    outside = world.tmp / "outside"
    os.rename(world.data / level, outside)
    os.symlink(outside, world.data / level)
    before = listing(outside)
    capsys.readouterr()
    assert world.clean() == 0
    assert listing(outside) == before and sdir(world.data).exists()
    assert "cannot be read" in the_line(capsys)


def _writers(store):
    return {
        "write": lambda: store.write("recall", M, {"a": 2}, best_effort=True),
        "update": lambda: store.update("recall", M, lambda v: {"a": 2}, best_effort=True),
        "append": lambda: store.append("shown", M, {"i": 2}, best_effort=True),
        "first-read": lambda: store.read("pins", M).status,
        "on_compact": lambda: store.on_compact(M)["recall"],
    }


@pytest.mark.parametrize("path", ["write", "update", "append", "first-read", "on_compact"])
def test_cl_a_writer_at_work_gives_busy(world, capsys, monkeypatch, path):
    world.record()
    world.store.write("recall", M, {"a": 1})
    world.store.write("seat-pins", SEAT, {"pins": [1]})
    world.age(days=400)
    world.seed(later=400)
    real = engram_state._take_lock
    seen, inside = [], []
    minds = world.data / "state" / "minds"

    def take(*a, **kw):
        if not inside:  # cleanup takes the lock of its note through here too
            inside.append(1)
            before = listing(minds)
            capsys.readouterr()
            seen.append((world.once(later=400), listing(minds) == before, stderr_lines(capsys)))
        return real(*a, **kw)

    monkeypatch.setattr(engram_state, "_take_lock", take)
    assert _writers(world.store)[path]() in ("ok", "missing")
    removed, unchanged, lines = seen[0]
    assert removed == 0 and unchanged and len(lines) == 1 and "busy" in lines[0]


def test_cl_removed_under_a_writer_that_has_not_locked_yet(world, monkeypatch):
    world.record()
    world.age(days=20)
    world.seed()
    removed = []
    calls = _at_the_session_lock(monkeypatch, lambda: removed.append(world.once()))
    assert world.store.write("recall", M, {"a": 2}) == "ok"
    assert removed == [1] and len(calls) == 2
    assert world.store.read("recall", M).value == {"a": 2}


def test_cl_two_cleanups_and_a_waking_writer_leave_the_new_folder(world, monkeypatch, capsys):
    """B opens the folder, it is removed, the writer makes it again, B gets its lock. A cleanup that
    starts while B walks gets `busy` on the note and removes nothing."""
    world.record()
    world.age(days=20)
    world.seed(later=200)
    real = fcntl.flock
    started, paused, release = threading.Event(), threading.Event(), threading.Event()
    done = {}

    def writer():
        done["write"] = world.store.write("recall", M, {"a": 2})

    thread = threading.Thread(target=writer)

    def flock(fd, op):
        mine = threading.current_thread() is thread
        folder = stat.S_ISDIR(os.fstat(fd).st_mode)
        if op & fcntl.LOCK_EX and folder and not mine and not started.is_set():  # B, about to lock it
            started.set()
            capsys.readouterr()
            done["a"] = world.once(later=200)  # A
            done["a-lines"] = stderr_lines(capsys)
            shutil.rmtree(sdir(world.data))
            thread.start()
            assert paused.wait(30)
            done["ino"] = os.stat(sdir(world.data)).st_ino
        elif op & fcntl.LOCK_SH and mine and not paused.is_set():  # the writer, folder made, not locked
            paused.set()
            assert release.wait(30)
        real(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    try:
        assert world.once(later=200) == 0
        assert done["a"] == 0 and len(done["a-lines"]) == 1 and "note is busy" in done["a-lines"][0]
        assert os.stat(sdir(world.data)).st_ino == done["ino"], "the new folder stayed"
    finally:
        release.set()
        if thread.ident:
            thread.join(30)
    assert done["write"] == "ok"


def _build_leaves(data, names, helpers, sid="s1", transcript=None):
    """main and `helpers` helper folders, each with data, lock and set-aside file of each state."""
    top = sdir(data, sid)
    for i in range(helpers + 1):
        leaf = top / ("main" if i == 0 else "helper-h%d" % i)
        leaf.mkdir(parents=True)
        for name in names:
            for suffix in (".json", ".lock", ".corrupt"):
                (leaf / (name + suffix)).write_text("")
        if transcript is not None:
            (leaf / (TP + ".json")).write_text(json.dumps({"path": str(transcript)}))


LIMITED = """
import json, resource, sys
import engram_state
resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
states = [{"name": n, "scope": "mind", "about": "t", "writers": [], "shape": "json", "where": "state/",
           "grows": "fixed", "sensitive": True} for n in ("transcript-path", "recall", "third")]
states.append({"name": "cleanup-seen", "scope": "seat", "about": "t", "writers": [], "shape": "json",
               "where": "state/", "grows": "can grow", "sensitive": False, "max_bytes": 1048576})
store = engram_state.StateStore(sys.argv[1], states=states)
print(*[store.cleanup("zzzz", now=float(sys.argv[2]) + (day - 7) * 86400) for day in range(8)])
"""


def test_cl_300_helpers_go_at_an_open_file_limit_of_256(world):
    _build_leaves(world.data, (TP, "recall", "third"), 300, transcript=world.transcript)
    world.age(days=20)
    proc = child(LIMITED, world.data, world.now, stderr=subprocess.PIPE)
    out, err = proc.communicate(timeout=60)
    assert out.split() == ["0"] * 7 + ["1"], err
    assert not sdir(world.data).exists()


def test_cl_the_bound_comes_from_the_list_and_the_helper_cap(world, monkeypatch):
    def expected(states):
        n = len([e for e in states if e["scope"] == "mind" and e["where"] == "state/"])
        leaves = 1 + engram_state.MAX_HELPER_FOLDERS
        return leaves * n * 3 + leaves + 1

    assert world.store.folder_bound() == expected(CL_STATES)
    assert StateStore(world.data, states=CL_STATES[:1]).folder_bound() == expected(CL_STATES[:1])
    monkeypatch.setattr(engram_state, "MAX_HELPER_FOLDERS", 2)
    assert world.store.folder_bound() == expected(CL_STATES)


def test_cl_a_legal_folder_at_the_helper_cap_goes(tmp_path):
    world = World(tmp_path, states=[_entry(TP), NOTE])
    _build_leaves(world.data, (TP,), engram_state.MAX_HELPER_FOLDERS, transcript=world.transcript)
    world.age(days=20)
    assert world.store.folder_bound() == 1 + 1001 + 3003  # the folder is exactly at its bound
    assert world.clean() == 1 and not sdir(world.data).exists()


def test_cl_an_over_bound_folder_stays_and_the_run_goes_on(world, capsys, monkeypatch):
    monkeypatch.setattr(engram_state, "MAX_HELPER_FOLDERS", 1)
    bound = world.store.folder_bound()
    leaf = world.record("s1")
    for i in range(3 * bound):
        (leaf / ("recall.json.%016x.tmp" % i)).write_text("")
    world.record("s2")
    world.age("s1", days=400)
    world.age("s2", days=400)
    world.seed()
    capsys.readouterr()
    big = os.stat(leaf).st_ino
    real = engram_state._entries
    yielded = []

    def counted(fd):
        mine = os.fstat(fd).st_ino == big
        for name in real(fd):
            if mine:
                yielded.append(name)
            yield name

    monkeypatch.setattr(engram_state, "_entries", counted)
    assert world.once() == 1
    assert len(yielded) == bound - 1  # bound + 1 entries: the folder, its leaf, and these
    assert len(os.listdir(leaf)) == 3 * bound + 2 and not sdir(world.data, "s2").exists()
    first = stderr_lines(capsys)[0]
    assert "over bound: %d entries seen, bound %d" % (bound + 1, bound) in first


def _visits(world, monkeypatch):
    seen = []
    real = world.store._clean_one

    def one(minds_fd, sid, *a):
        seen.append(sid)
        return real(minds_fd, sid, *a)

    monkeypatch.setattr(world.store, "_clean_one", one)
    return seen


def _many(world, live, quiet=()):
    """Folders of 4 entries each: the folder, main, the record and its lock."""
    for sid in [*live, *quiet]:
        world.record(sid)
        world.age(sid, days=20 if sid in quiet else 1)


@pytest.mark.parametrize("quiet", ["s05", "s10"], ids=["middle", "after-all-the-live-ones"])
def test_cl_runs_that_start_across_a_store_over_the_budget_remove_its_quiet_folder(world, monkeypatch, quiet):
    """Three folders for one run. The last run starts at the last name and goes on at the first."""
    monkeypatch.setattr(engram_state, "CLEANUP_BUDGET", 12)
    names = ["s%02d" % i for i in range(11)]
    _many(world, [n for n in names if n != quiet], [quiet])
    seen = _visits(world, monkeypatch)
    minds = world.data / "state" / "minds"
    removed = [world.once(later=day - DATES, place=sorted(os.listdir(minds)).index(first))
               for day in range(DATES + 1) for first in ("s01", "s04", "s07", "s10")]
    assert sum(removed) == 1 and not sdir(world.data, quiet).exists()
    assert set(seen) == set(names)
    assert seen[:12][-3:] == ["s10", "s00", "s01"]


def test_cl_where_a_run_starts(world, monkeypatch):
    """At the given place in the sorted names and round once. The starting id has no say."""
    _many(world, ["s1", "s2", "s3"])
    seen = _visits(world, monkeypatch)
    orders = [["s1", "s2", "s3"], ["s2", "s3", "s1"], ["s3", "s1", "s2"]]
    for start in ("a0", "s2x", "zzzz"):
        for place, order in enumerate(orders):
            del seen[:]
            world.once(start, place=place)
            assert seen == order, (start, place)


def test_cl_the_starting_folder_takes_no_place(world, monkeypatch):
    _many(world, ["s1", "s2", "s3"])
    seen = _visits(world, monkeypatch)
    counts = []
    world.store._first = lambda count: counts.append(count) or 1
    world.once("s2")
    assert counts == [2] and seen == ["s3", "s1"]


@pytest.mark.parametrize("others", [[], ["s1"]], ids=["no-folder", "only-the-starting-one"])
def test_cl_a_run_with_no_folder_to_look_at_needs_no_place(world, capsys, others):
    (world.data / "state" / "minds").mkdir(parents=True)
    _many(world, others)
    del world.store._first
    assert world.clean("s1") == 0 and stderr_lines(capsys) == []


def test_cl_a_due_folder_behind_folders_that_use_up_the_budget(tmp_path, monkeypatch):
    """The names are a1, a2, a3 (live) and d1 (due), 4 entries each, so a budget of 12 is three folders.
    Every starting id sorts after them. From place 0 a run sees a1, a2, a3 and stops. From place 1 it
    sees a2, a3, d1; from 2 it sees a3, d1; from 3 it sees d1 first. So d1 goes from 1, 2 and 3."""
    monkeypatch.setattr(engram_state, "CLEANUP_BUDGET", 12)
    worlds, gone_from = [], set()
    for place in range(4):
        (tmp_path / str(place)).mkdir()
        world = World(tmp_path / str(place))
        worlds.append(world)
        _many(world, ["a1", "a2", "a3"], ["d1"])
        if world.clean("zzzz", place=place):
            assert not sdir(world.data, "d1").exists()
            gone_from.add(place)
    assert gone_from == {1, 2, 3}
    for i in range(10):
        assert worlds[0].clean("zzz%d" % i, place=0) == 0
    assert sdir(worlds[0].data, "d1").exists()


def _random(monkeypatch, number):
    monkeypatch.setattr(os, "urandom", lambda size: number.to_bytes(size, "big"))


def test_cl_the_random_place_is_any_place_and_no_other(store, monkeypatch):
    places = set()
    for number in [*range(21), 2 ** 64 - 1]:
        _random(monkeypatch, number)
        places.add(store._first(7))
    assert places == set(range(7))
    _random(monkeypatch, 4999)  # a draw that stops at 255 would miss this place
    assert store._first(5000) == 4999


def test_cl_the_random_bytes_choose_the_first_folder(world, monkeypatch):
    _many(world, ["s1", "s2", "s3"])
    seen = _visits(world, monkeypatch)
    del world.store._first
    firsts = []
    for number in (0, 1, 2):
        _random(monkeypatch, number)
        del seen[:]
        world.once("zzzz")
        firsts.append(seen[0])
    assert firsts == ["s1", "s2", "s3"]


def _meanwhile(world, monkeypatch, before, action):
    """Run `action` once, just before the store's method `before`, on a later tick of the file clock."""
    real = getattr(world.store, before)
    done = []

    def hooked(*a, **kw):
        if not done:
            time.sleep(0.05)
            done.append(action())
        return real(*a, **kw)

    monkeypatch.setattr(world.store, before, hooked)
    return done


@pytest.mark.parametrize("what, before", [("state", "_clean_one"), ("state", "_scan"),
                                          ("transcript", "_clean_one"), ("transcript", "_record")])
def test_cl_what_changes_after_the_run_began_is_young_and_not_newer_than_the_clock(
        world, capsys, monkeypatch, what, before):
    leaf = world.record()
    world.age(days=20)
    world.seed()  # the run below, on the real clock, is the eighth date

    def state():
        if before == "_scan":  # the lock is held: no writer of the module gets here
            os.utime(leaf / (TP + ".json"))
        else:
            assert world.store.write("recall", M, {"a": 1}) == "ok"

    def transcript():
        with open(world.transcript, "a", encoding="utf-8") as f:
            f.write("more")

    done = _meanwhile(world, monkeypatch, before, state if what == "state" else transcript)
    capsys.readouterr()
    assert world.store.cleanup("zzzz") == 0
    assert done and leaf.exists()
    assert stderr_lines(capsys) == []


def test_cl_a_clock_that_is_passed_is_used_for_entries_and_transcripts(world, capsys):
    world.record()
    world.age(days=1)
    world.stamp(world.transcript, 0)
    assert world.clean(later=20) == 1
    assert "transcript unchanged, quiet 28 days" in the_line(capsys)


def test_cl_a_folder_larger_than_the_rest_of_the_budget_is_finished_then_the_run_stops(world, monkeypatch):
    monkeypatch.setattr(engram_state, "CLEANUP_BUDGET", 6)
    _many(world, [], ["s1", "s2", "s3"])
    assert world.clean("s0") == 2
    assert os.listdir(world.data / "state" / "minds") == ["s3"]
    assert world.clean("s2") == 1


def test_cl_the_budget_is_5000():
    assert engram_state.CLEANUP_BUDGET == 5000


def test_cl_a_garbage_name_does_not_stop_the_walk(world):
    world.record("s1")
    world.age("s1", days=20)
    minds = world.data / "state" / "minds"
    (minds / "A garbage name").write_text("x")
    assert world.clean("0") == 1 and not sdir(world.data).exists()


def test_cl_a_name_that_is_not_utf8_does_not_stop_the_walk(world):
    world.record("s1")
    world.age("s1", days=20)
    try:
        (world.data / "state" / "minds" / b"\xff".decode("utf-8", "surrogateescape")).mkdir()
    except OSError as exc:
        if exc.errno != errno.EILSEQ:  # the Mac file system takes no name that is not UTF-8
            raise
        pytest.skip("this file system takes no file name that is not UTF-8")
    assert world.clean("0") == 1 and not sdir(world.data).exists()


@pytest.mark.parametrize("start", [None, "", "UPPER", 5, "unknown"])
def test_cl_no_usable_starting_id_removes_nothing(world, capsys, start):
    world.record()
    world.age(days=400)
    assert world.store.cleanup(start, now=world.now) == 0
    assert sdir(world.data).exists()
    assert "no usable starting session id" in the_line(capsys)


def test_cl_the_starting_session_stays(world, capsys):
    world.record(path="gone")
    world.age(days=400)
    assert world.clean("s1") == 0 and sdir(world.data).exists()
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("record", [[], [_entry(TP, where="old.json")], [_entry(TP, scope="seat")]],
                         ids=["absent", "old-path", "seat"])
def test_cl_a_list_without_the_record_removes_nothing(world, capsys, record):
    world.record()
    world.age(days=400)
    store = StateStore(world.data, states=record + CL_STATES[1:])
    assert store.cleanup("zzzz", now=world.now) == 0 and sdir(world.data).exists()
    assert "no transcript record in the list" in the_line(capsys)


def test_cl_nothing_to_look_at(world, tmp_path, capsys, monkeypatch):
    assert world.clean() == 0 and listing(world.data) == {}
    assert stderr_lines(capsys) == []
    assert StateStore(None, states=CL_STATES).cleanup("s1") == 0
    assert "unreadable" in the_line(capsys)
    monkeypatch.setenv("ENGRAM_HOME", str(world.data))
    assert engram_state.cleanup("s1") == 0 and listing(world.data) == {}
    assert engram_state.mind_state_health()["declared"] is True


def test_cl_the_module_call_removes(tmp_path, monkeypatch):
    world = World(tmp_path, states=[e for e in engram_state.STATES if e["name"] in (TP, SEEN)])
    world.record(path="gone")
    world.age(days=91)
    world.seed()
    monkeypatch.setenv("ENGRAM_HOME", str(world.data))
    assert engram_state.cleanup("zzzz", now=world.now) == 1


def _verdict_cases(world, monkeypatch, case):
    leaf = world.record()
    world.age(days=1 if case == "recent" else 400)
    if case == "unknown":
        (leaf / "notes").write_text("x")
    elif case == "over-bound":
        monkeypatch.setattr(engram_state, "MAX_HELPER_FOLDERS", 0)
        for i in range(30):
            (leaf / ("recall.json.%016x.tmp" % i)).write_text("")
    elif case == "partly":
        monkeypatch.setattr(os, "rmdir", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EBUSY, "x")))
    elif case == "changed":
        _after_the_scan(world, monkeypatch, lambda: (leaf / "shown.jsonl").write_text("x"))
    elif case == "unreadable-record":
        _load_says(monkeypatch, "unreadable")
    elif case == "replaced":
        monkeypatch.setattr(engram_state, "_still_named", lambda *a: False)
    elif case == "list-error":
        _listing_fails(monkeypatch, leaf)
    return leaf


@pytest.mark.parametrize("case", ["removed", "recent", "busy", "unknown", "over-bound", "partly", "changed",
                                  "unreadable-record", "replaced", "list-error"])
def test_cl_no_descriptor_is_left_open(world, monkeypatch, case):
    _verdict_cases(world, monkeypatch, case)
    guard = held_session(world.data) if case == "busy" else contextlib.nullcontext()
    with guard:
        before = _fd_count()
        assert world.clean() == (1 if case == "removed" else 0)
        assert _fd_count() == before
        world.store.mind_state_health(now=world.now)
        assert _fd_count() == before


def test_cl_no_id_name_or_path_on_stderr(tmp_path, capsys, monkeypatch):
    mark = "markerword"
    world = World(tmp_path)
    world.transcript = tmp_path / (mark + "-transcript")
    world.transcript.write_text("x")
    world.stamp(world.transcript, 1000)
    world.record(mark + "-goes", agent=mark)
    world.record(mark + "-gone", path=str(tmp_path / mark / "nowhere"))
    leaf = world.record(mark + "-unknown")
    (leaf / (mark + "-file")).write_text("x")
    world.record(mark + "-long", path="/" + mark * 600)
    for sid in ("goes", "gone", "unknown", "long"):
        world.age("%s-%s" % (mark, sid), days=400)
    (world.data / "state" / "minds" / (mark.upper() + ".bad")).mkdir()
    capsys.readouterr()
    assert world.clean(mark + "-start") == 2
    monkeypatch.setattr(os, "rmdir", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EBUSY, mark)))
    world.record(mark + "-partly")
    world.age(mark + "-partly", days=400)
    assert world.clean(mark + "-start") == 0
    world.store.cleanup(mark.upper())
    err = capsys.readouterr().err
    assert "partly removed" in err and err.count("\n") >= 7
    assert mark not in err.lower() and str(tmp_path) not in err


def _times(data):
    """Kind, mode and times of everything that is not state/minds/ or below it."""
    out = {}
    for base, dirs, files in os.walk(data):
        if os.path.relpath(base, data) == "state":
            dirs.remove("minds")
        for n in ["."] + files:
            st = os.lstat(os.path.join(base, n))
            out[os.path.relpath(os.path.join(base, n), data)] = (st.st_mode, st.st_mtime_ns, st.st_ctime_ns)
    return out


# Removed-test: tests/test_engram_state_5368.py::test_cl_nothing_outside_minds_changes — renamed to the
# test below: cleanup now writes its note outside minds/.
def test_cl_nothing_outside_minds_and_the_note_changes(world):
    world.record()
    world.store.write("seat-pins", SEAT, {"pins": [1]})
    (world.data / "config.json").write_text("{}")
    os.chmod(world.data / "state", 0o755)  # cleanup and the health call change no mode either
    os.chmod(world.data / "state" / "seat", 0o755)
    world.age(days=20)
    world.seed()
    for part in ("state", "state/seat"):
        os.chmod(world.data / part, 0o755)  # the note is written as any state is: its folders are narrowed
    assert list(noted(world)) == ["s1"]
    before = _times(world.data)
    assert world.once() == 1
    world.store.mind_state_health(now=world.now)
    after = _times(world.data)
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    assert changed <= {"state", "state/seat", "state/seat/cleanup-seen.json"}
    assert noted(world) == {}  # the content, not the times: two writes in one clock tick can share them


def test_cl_health_counts_leaves_and_changes_nothing(world, capsys, monkeypatch):
    world.record("s1", path=None)
    world.record("s2", path=None)
    world.record("s2", agent="a1", path="gone")
    world.record("s3", raw=b"{")
    world.record("s4")
    for sid, days in (("s1", 5), ("s2", 30), ("s3", 7), ("s4", 400)):
        world.age(sid, days=days)
    os.chmod(mdir(world.data, "s3") / (TP + ".json"), 0o644)
    world.stamp(world.transcript, 1)
    real = fcntl.flock
    locks = []
    monkeypatch.setattr(fcntl, "flock", lambda fd, op: locks.append(op) or real(fd, op))
    before = listing(world.data), stat.S_IMODE(os.stat(mdir(world.data, "s3") / (TP + ".json")).st_mode)
    capsys.readouterr()
    assert world.store.mind_state_health(now=world.first) == {
        "declared": True,
        "no_record": {"leaves": 2, "oldest_days": 30},
        "gone": {"leaves": 1, "oldest_days": 30},
        "corrupt": {"leaves": 1, "oldest_days": 7},
        "over_bound": 0,
        "not_read": 0,
    }
    after = listing(world.data), stat.S_IMODE(os.stat(mdir(world.data, "s3") / (TP + ".json")).st_mode)
    assert after == before and after[1] == 0o644 and locks == [] and stderr_lines(capsys) == []


def test_cl_health_over_bound_not_read_and_undeclared(world, monkeypatch):
    monkeypatch.setattr(engram_state, "MAX_HELPER_FOLDERS", 0)
    leaf = world.record("s1", path=None)
    for i in range(30):
        (leaf / ("recall.json.%016x.tmp" % i)).write_text("")
    world.record("s2", path=None)
    (world.data / "state" / "minds" / "Bad.Name").mkdir()
    world.age("s2", days=3)
    none = {"leaves": 0, "oldest_days": None}
    assert world.store.mind_state_health(now=world.first) == {
        "declared": True, "no_record": {"leaves": 1, "oldest_days": 3}, "gone": none, "corrupt": none,
        "over_bound": 1, "not_read": 1}
    other = StateStore(world.data, states=CL_STATES[1:])
    assert other.mind_state_health(now=world.first) == {
        "declared": False, "no_record": None, "gone": None, "corrupt": None, "over_bound": 1, "not_read": 1}


@pytest.mark.parametrize("trouble", ["listing", "owner"])
def test_cl_health_says_when_a_leaf_could_not_be_looked_at(world, monkeypatch, trouble):
    world.record("s1", path=None)
    leaf = world.record("s1", agent="a1", path=None)
    {"listing": _listing_fails, "owner": _not_ours}[trouble](monkeypatch, leaf)
    health = world.store.mind_state_health(now=world.now)
    assert health["not_read"] == 1 and health["no_record"]["leaves"] == 1


def test_cl_health_of_an_empty_and_of_an_unreadable_store(world, capsys):
    none = {"leaves": 0, "oldest_days": None}
    assert world.store.mind_state_health() == {
        "declared": True, "no_record": none, "gone": none, "corrupt": none, "over_bound": 0, "not_read": 0}
    assert StateStore(None, states=CL_STATES).mind_state_health() == {
        "declared": True, "no_record": None, "gone": None, "corrupt": None, "over_bound": None, "not_read": None}


def test_cl_the_real_record_entry():
    entry = next(e for e in engram_state.STATES if e["name"] == TP)
    assert (entry["scope"], entry["shape"], entry["sensitive"], entry["where"], entry.get("on_compact", "keep"),
            entry["writers"]) == ("mind", "json", True, "state/", "keep",
                                  ["hooks/claude/engram-state-start-hook.py",
                                   "hooks/claude/engram-lesson-tripwire-hook.py",
                                   "hooks/claude/_hooklib.py"])


def test_cl_the_transcript_is_never_opened(world, monkeypatch):
    world.record()
    world.age(days=20)
    opened = []
    real_os, real_open = os.open, builtins.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: opened.append(p) or real_os(p, *a, **k))
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: opened.append(p) or real_open(p, *a, **k))
    world.store.mind_state_health(now=world.now)
    assert world.clean() == 1
    assert opened and not [p for p in opened if "transcript.jsonl" in str(p)]


# ---------------------------------------------------------------- cleanup counts dates with a look

def note_file(data):
    return data / "state" / "seat" / (SEEN + ".json")


def noted(world):
    """The entries of the note, {session id: [first, mark, count, date]}."""
    return json.loads(note_file(world.data).read_text())["seen"]


def put_note(world, value):
    note_file(world.data).write_text(json.dumps(value))


def due(world, sid="s1", path="there", age=20):
    """One session folder that is due at the first date and stays unchanged."""
    leaf = world.record(sid, path=path)
    world.age(sid, days=age)
    return leaf


def test_cl_the_note_is_a_declared_seat_state():
    entry = next(e for e in engram_state.STATES if e["name"] == SEEN)
    assert (entry["scope"], entry["where"], entry["shape"], entry["on_corrupt"], entry["sensitive"],
            entry["max_bytes"]) == ("seat", "state/", "json", "set_aside", False, 1048576)
    assert engram_state.CLEANUP_LOOK_DATES == DATES
    assert engram_state.CLEANUP_SEEN_MAX == 5000


def test_cl_the_folder_stays_seven_times_and_goes_on_the_eighth(world, capsys):
    due(world)
    for day in range(DATES):
        assert world.once(later=day) == 0 and sdir(world.data).exists()
        first, mark, count, date = noted(world)["s1"]
        assert (first, count, date) == (world.now, day, int((world.now + day * DAY) // DAY))
        assert len(mark) == 64 and set(mark) <= set("0123456789abcdef")
        assert stderr_lines(capsys) == []  # a look prints no line
    assert world.once(later=DATES) == 1 and not sdir(world.data).exists()
    assert "removed a session folder: transcript unchanged, quiet" in the_line(capsys)
    assert noted(world) == {}


def test_cl_the_same_date_counts_once_and_an_earlier_one_not_at_all(world):
    due(world, age=60)
    world.once()
    world.once(later=1)
    entry = noted(world)["s1"]
    assert entry[2] == 1
    for later in (1, 1, 1, 0.999999, 1):
        assert world.once(later=later) == 0
    assert noted(world)["s1"] == entry
    # an earlier date: the last counted date is now in the future, so this is a first look
    assert world.once(later=0) == 0
    assert noted(world)["s1"][2:] == [0, int(world.now // DAY)]


def test_cl_the_date_is_the_utc_date(world):
    """Two looks one second apart, on both sides of midnight UTC, are two dates; two looks 23 hours
    apart inside one UTC date are one."""
    due(world, age=60)
    midnight = (world.now // DAY) * DAY
    for clock, count in ((midnight + 1, 0), (midnight + 82800, 0), (midnight + DAY - 1, 0), (midnight + DAY, 1)):
        assert world.store.cleanup("zzzz", now=clock) == 0
        assert noted(world)["s1"][2:] == [count, int(midnight // DAY) + count]


def test_cl_a_first_look_in_the_future_is_a_first_look_again(world):
    due(world, age=60)
    world.once()
    note = noted(world)["s1"]
    put_note(world, {"seen": {"s1": [world.now + 1, note[1], 6, note[3] - 1]}})
    assert world.once() == 0
    assert noted(world)["s1"] == [world.now, note[1], 0, note[3]]


def test_cl_one_start_adds_at_most_one(world):
    due(world)
    world.once()
    assert world.once(later=300) == 0
    assert noted(world)["s1"][2] == 1


def test_cl_a_clock_that_jumps_between_two_wrong_dates_removes_nothing(world):
    due(world)
    for i in range(40):
        assert world.once(later=25 if i % 2 else 15) == 0
    assert sdir(world.data).exists()


# -- the mark: a change of one part between two looks starts the count over

def _keep_times(path, change):
    """Run `change`, then give `path` the times it had."""
    st = os.lstat(path)
    change()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)


def _marked_world(world):
    """A due folder with a helper, a transcript of its own, and six counted dates."""
    leaf = world.record()
    world.store.write("recall", M, {"a": 1})
    world.record(agent="a1")
    world.age(days=200)
    world.seed()
    assert noted(world)["s1"][2] == 6
    return leaf


def _grow(path):
    with open(path, "a", encoding="utf-8") as f:
        f.write("more words")


def _part_change(world, leaf, part):
    record = leaf / (TP + ".json")
    if part == "session-folder-time":
        world.stamp(leaf.parent, 201)
    elif part == "leaf-name":
        _keep_times(leaf.parent, lambda: os.rename(leaf.parent / "helper-a1", leaf.parent / "helper-a2"))
    elif part == "leaf-time":
        world.stamp(leaf, 201)
    elif part == "file-name":
        _keep_times(leaf, lambda: os.rename(leaf / "recall.json", leaf / "recall.corrupt"))
    elif part == "file-time":
        world.stamp(leaf / "recall.json", 201)
    elif part == "lock-file-time":
        world.stamp(leaf / "recall.lock", 201)
    elif part == "file-size":
        _keep_times(leaf / "recall.json", lambda: (leaf / "recall.json").write_text('{"a": 1000000}'))
    elif part == "transcript-time":
        world.stamp(world.transcript, 999)
    elif part == "transcript-size":
        _keep_times(world.transcript, lambda: _grow(world.transcript))
    elif part in ("file-time-by-a-microsecond", "transcript-time-by-a-microsecond"):
        path = world.transcript if part.startswith("transcript") else leaf / "recall.json"
        st = os.stat(path)
        inside = st.st_mtime_ns % 10**9 < 5 * 10**8  # stay inside the same second
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + (1000 if inside else -1000)))
    elif part == "transcript-grew-while-its-time-went-back":
        _grow(world.transcript)
        world.stamp(world.transcript, 1030)


@pytest.mark.parametrize("part", [
    "nothing", "session-folder-time", "leaf-name", "leaf-time", "file-name", "file-time", "lock-file-time",
    "file-size", "transcript-time", "transcript-size", "file-time-by-a-microsecond",
    "transcript-time-by-a-microsecond", "transcript-grew-while-its-time-went-back"])
def test_cl_a_change_of_one_part_of_the_mark_starts_the_count_over(world, part):
    leaf = _marked_world(world)
    before = noted(world)["s1"]
    _part_change(world, leaf, part)
    if part == "nothing":
        assert world.once() == 1
        return
    assert world.once() == 0 and sdir(world.data).exists()
    after = noted(world)["s1"]
    assert after[2] == 0 and after[1] != before[1]


def test_cl_the_kind_of_the_transcript_record_is_in_the_mark(world):
    """A record that leads nowhere and one that is corrupt, of the same size and time: no transcript
    is statted for either, so only the kind differs."""
    leaf = world.record(path="/nowhere-there")
    record = leaf / (TP + ".json")
    world.age(days=200)
    world.seed()
    size = record.stat().st_size
    _keep_times(record, lambda: record.write_text(record.read_text().replace("/nowhere-there", "xnowhere-there")))
    assert record.stat().st_size == size
    assert world.once() == 0 and noted(world)["s1"][2] == 0


def test_cl_two_different_folders_do_not_give_the_same_bytes():
    st = SimpleNamespace(st_mtime_ns=1, st_size=2)

    def mark(*names):
        scan = SimpleNamespace(mtime_ns=1, leaf_mtime_ns={"main": 1}, leaves={"main": {n: st for n in names}},
                               records={"main": ("missing", None)})
        return engram_state._folder_mark(scan)

    assert mark("a", "b") == mark("b", "a")  # sorted
    assert mark('a", 1, 2], ["b') != mark("a", "b")
    assert mark("a,1,2,b") != mark("a", "b")


def test_cl_ten_looks_on_ten_dates_give_the_same_mark(world, monkeypatch):
    """With the limit out of the way: neither the looks, nor the locks that cleanup and a reader take,
    nor an access time changes the mark."""
    monkeypatch.setattr(engram_state, "CLEANUP_LOOK_DATES", 100)
    leaf = world.record()
    world.store.write("recall", M, {"a": 1})
    world.age(days=20)
    marks = set()
    for day in range(10):
        assert world.store.read("recall", M).value == {"a": 1}
        with held_session(world.data):
            pass
        for name in ("recall", TP):
            fd = os.open(leaf, os.O_RDONLY)
            os.close(engram_state._take_lock(fd, name))
            os.close(fd)
        for path in (leaf / "recall.json", world.transcript):
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns + 10**12, st.st_mtime_ns))
        assert world.once(later=day) == 0
        marks.add(noted(world)["s1"][1])
    assert len(marks) == 1 and noted(world)["s1"][2] == 9


# -- the note's entries

def _good_six(world):
    """A due folder whose entry has six counted dates and would go at the next run."""
    due(world, age=60)
    world.once()
    mark = noted(world)["s1"][1]
    today = int(world.now // DAY)
    return [world.now - 10 * DAY, mark, 6, today - 1]


def test_cl_a_well_formed_entry_with_six_dates_goes(world):
    put_note(world, {"seen": {"s1": _good_six(world)}})
    assert world.once() == 1


def _with(index, value):
    def change(entry, world):
        out = list(entry)
        out[index] = value(world) if callable(value) else value
        return out
    return change


MALFORMED = {
    "not-a-list": lambda e, w: {"first": e[0]},
    "text": lambda e, w: "x",
    "null": lambda e, w: None,
    "too-few": lambda e, w: e[:3],
    "too-many": lambda e, w: e + [1],
    "first-text": _with(0, "1"),
    "first-bool": _with(0, True),
    "first-null": _with(0, None),
    "first-nan": _with(0, float("nan")),
    "first-inf": _with(0, float("inf")),
    "first-minus-inf": _with(0, float("-inf")),
    "first-in-the-future": _with(0, lambda w: w.now + 1),
    "mark-number": _with(1, 5),
    "mark-null": _with(1, None),
    "mark-short": _with(1, "a" * 63),
    "mark-other": _with(1, "a" * 64),
    "count-bool": _with(2, True),
    "count-float": _with(2, 6.0),
    "count-text": _with(2, "6"),
    "count-nan": _with(2, float("nan")),
    "count-negative": _with(2, -1),
    "count-seven": _with(2, 7),
    "count-huge": _with(2, 10**30),
    "date-bool": _with(3, False),
    "date-text": _with(3, "1"),
    "date-float": _with(3, 1.0),
    "date-nan": _with(3, float("nan")),
    "date-null": _with(3, None),
    "date-in-the-future": _with(3, lambda w: int(w.now // DAY) + 1),
}


@pytest.mark.parametrize("case", MALFORMED)
def test_cl_a_malformed_entry_is_a_first_look(world, capsys, case):
    """The cases with a malformed mark do not test the check of its shape alone: such a mark is never equal
    to the fresh one, and that by itself makes a first look."""
    good = _good_six(world)
    put_note(world, {"seen": {"s1": MALFORMED[case](good, world)}})
    capsys.readouterr()
    assert world.once() == 0 and sdir(world.data).exists()
    assert stderr_lines(capsys) == []
    assert noted(world)["s1"] == [world.now, good[1], 0, int(world.now // DAY)]


def test_cl_the_look_has_the_date_of_the_second_reading_of_the_clock(world, monkeypatch):
    """Midnight passes between the reading after the scan and the one after the transcripts."""
    world.record()
    world.age()
    midnight = world.now // DAY * DAY
    readings = [midnight - 1]
    monkeypatch.setattr(engram_state, "time", SimpleNamespace(
        time=lambda: readings.pop() if readings else midnight + 1, monotonic=time.monotonic, sleep=time.sleep))
    assert world.store.cleanup("zzzz") == 0
    (first, _, count, date), = noted(world).values()
    assert (first, count, date) == (midnight + 1, 0, int(midnight // DAY))


@pytest.mark.parametrize("value", [{}, {"seen": []}, {"seen": "s1"}, {"seen": 5}, {"seen": None}, {"other": 1}],
                         ids=["empty", "list", "text", "number", "null", "no-seen"])
def test_cl_a_note_without_a_dict_of_entries_is_empty(world, value):
    good = _good_six(world)
    put_note(world, value)
    assert world.once() == 0
    assert noted(world)["s1"][2] == 0 and noted(world)["s1"][1] == good[1]


@pytest.mark.parametrize("how", ["missing", "corrupt", "not-a-dict", "unreadable", "too-large", "locked"])
def test_cl_a_note_that_cannot_be_used_removes_nothing(world, capsys, how):
    good = _good_six(world)
    put_note(world, {"seen": {"s1": good}})
    note = note_file(world.data)
    held = contextlib.nullcontext()
    if how == "missing":
        note.unlink()
    elif how == "corrupt":
        note.write_text("{")
    elif how == "not-a-dict":
        note.write_text("[1]")
    elif how == "unreadable":
        note.unlink()
        note.mkdir()
    elif how == "too-large":
        note.write_text(json.dumps({"seen": {"s1": good}}) + " " * 1048576)
    else:
        held = Holder(note.parent / (SEEN + ".lock"))
    capsys.readouterr()
    with held:
        assert world.once() == 0 and sdir(world.data).exists()
    lines = stderr_lines(capsys)
    if how == "missing":
        assert lines == []
    else:
        words = {"corrupt": "corrupt", "not-a-dict": "corrupt", "unreadable": "unreadable",
                 "too-large": "too_large", "locked": "note is busy"}[how]
        assert len(lines) == 1 and words in lines[0], lines
    if how in ("missing", "corrupt", "not-a-dict"):
        assert noted(world)["s1"][2] == 0
    if how in ("corrupt", "not-a-dict"):
        assert (note.parent / (SEEN + ".corrupt")).exists()


def test_cl_a_note_that_cannot_be_written_after_the_walk_says_one_line(world, capsys, monkeypatch):
    due(world, "s1")
    world.seed()
    due(world, "s2")
    real = engram_state._put_file

    def put(fd, entry, text):
        if entry["name"] == SEEN:
            raise engram_state._Status("unreadable", errno.ENOSPC)
        return real(fd, entry, text)

    monkeypatch.setattr(engram_state, "_put_file", put)
    before = note_file(world.data).read_bytes()
    capsys.readouterr()
    assert world.once() == 1  # what was removed had its dates
    assert not sdir(world.data).exists() and sdir(world.data, "s2").exists()
    lines = stderr_lines(capsys)
    assert len(lines) == 2 and "removed a session folder" in lines[0] and "cleanup-seen: unreadable" in lines[1]
    assert note_file(world.data).read_bytes() == before


class _Stop(BaseException):
    pass


def test_cl_a_run_that_is_stopped_during_the_walk_leaves_the_note_as_it_was(world, monkeypatch):
    """Counts are late, never early."""
    due(world, "s1")
    world.seed()
    due(world, "s2")
    before = note_file(world.data).read_bytes()

    def stop():
        raise _Stop

    monkeypatch.setattr(world.store, "_after_scan", stop)
    with pytest.raises(_Stop):
        world.once()
    assert note_file(world.data).read_bytes() == before


KILLED_IN_THE_WALK = """
import os, signal, sys
import engram_state
entry = lambda name, scope: {"name": name, "scope": scope, "about": "t", "writers": [], "shape": "json",
                             "where": "state/", "grows": "fixed", "sensitive": True, "max_bytes": 1048576}
store = engram_state.StateStore(sys.argv[1], states=[entry("transcript-path", "mind"), entry("cleanup-seen", "seat")])
store._first = lambda count: 0
store._after_scan = lambda: os.kill(os.getpid(), signal.SIGKILL)
store.cleanup("zzzz", now=float(sys.argv[2]))
"""


def test_cl_a_killed_run_leaves_the_note_and_its_lock_free(tmp_path):
    world = World(tmp_path, states=[_entry(TP), NOTE])
    due(world, "s1")
    world.seed()
    due(world, "s0")  # looked at first, so it would be in a note written before the end
    before = note_file(world.data).read_bytes()
    proc = child(KILLED_IN_THE_WALK, world.data, world.now)
    proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    assert note_file(world.data).read_bytes() == before
    assert world.once() == 1


def test_cl_a_second_cleanup_during_the_walk_neither_counts_nor_removes(world, monkeypatch, capsys):
    """Two starts at one time cannot both count: the note's lock is held over the walk."""
    due(world, "s1")
    world.seed()
    other = StateStore(world.data, states=CL_STATES)
    done = []
    real = world.store._clean_one

    def one(*a):
        out = real(*a)
        if not done:  # after the only folder, before the note is written
            capsys.readouterr()
            done.append((other.cleanup("zzzz", now=world.now + DAY), stderr_lines(capsys)))
        return out

    due(world, "s2")
    monkeypatch.setattr(world.store, "_clean_one", one)
    assert world.once() == 1
    assert done[0][0] == 0 and len(done[0][1]) == 1 and "note is busy" in done[0][1][0]
    assert sdir(world.data, "s2").exists()


TWO_STARTS = """
import sys, time
import engram_state
entry = lambda name, scope: {"name": name, "scope": scope, "about": "t", "writers": [], "shape": "json",
                             "where": "state/", "grows": "fixed", "sensitive": True, "max_bytes": 1048576}
store = engram_state.StateStore(sys.argv[1], states=[entry("transcript-path", "mind"), entry("cleanup-seen", "seat")])
print("ready", flush=True)
sys.stdin.readline()
print(store.cleanup(sys.argv[2], now=float(sys.argv[3])))
"""


@pytest.mark.parametrize("eighth", [True, False], ids=["on-the-eighth-date", "on-an-earlier-date"])
def test_cl_two_processes_at_one_time(tmp_path, eighth):
    world = World(tmp_path, states=[_entry(TP), NOTE])
    due(world)
    for before in range(DATES, 0 if eighth else 4, -1):
        world.once(later=-before)
    count = noted(world)["s1"][2]
    procs = [child(TWO_STARTS, world.data, "zzz%d" % i, world.now) for i in range(2)]
    assert [p.stdout.readline().strip() for p in procs] == ["ready", "ready"]
    for p in procs:
        p.stdin.write("go\n")
        p.stdin.flush()
    removed = [int(p.communicate(timeout=30)[0]) for p in procs]
    assert [p.returncode for p in procs] == [0, 0]
    assert sum(removed) == (1 if eighth else 0)
    if not eighth:
        assert noted(world)["s1"][2] == count + 1


def test_cl_a_folder_that_is_made_again_has_a_first_look(world):
    due(world)
    assert world.clean() == 1
    due(world)
    assert world.once(later=1) == 0
    assert noted(world)["s1"][2] == 0


@pytest.mark.parametrize("left", [0, 1], ids=["nothing-else", "with-a-young-folder"])
def test_cl_an_id_whose_folder_is_gone_leaves_the_note(world, left):
    due(world, "s1")
    world.once()
    shutil.rmtree(sdir(world.data))
    if left:
        world.record("s2")
    assert world.once() == 0
    assert noted(world) == {}


@pytest.mark.parametrize("why", ["not-due", "young-transcript", "busy", "unknown-file", "a-link", "a-file",
                                 "read-error", "the-starting-one"])
def test_cl_an_entry_goes_when_its_folder_is_not_due_or_is_kept(world, monkeypatch, why):
    leaf = due(world)
    world.seed()
    assert noted(world)["s1"][2] == 6
    held = contextlib.nullcontext()
    start = "zzzz"
    top = sdir(world.data)
    if why == "not-due":
        world.stamp(leaf / (TP + ".lock"), -DATES)
    elif why == "young-transcript":
        world.stamp(world.transcript, -DATES)
    elif why == "busy":
        held = held_session(world.data)
    elif why == "unknown-file":
        (leaf / "notes").write_text("x")
    elif why in ("a-link", "a-file"):
        shutil.rmtree(top)
        os.symlink(world.tmp, top) if why == "a-link" else top.write_text("x")
    elif why == "read-error":
        _listing_fails(monkeypatch, leaf)
    else:
        start = "s1"
    with held:
        assert world.once(start) == 0
    assert noted(world) == {}


def test_cl_entries_of_folders_that_the_budget_did_not_reach_stay(world, monkeypatch):
    for sid in ("s1", "s2", "s3"):
        due(world, sid)
    world.once()
    before = noted(world)
    monkeypatch.setattr(engram_state, "CLEANUP_BUDGET", 4)  # one folder
    assert world.once(later=1) == 0
    after = noted(world)
    assert after["s1"][2] == 1 and (after["s2"], after["s3"]) == (before["s2"], before["s3"])


def test_cl_an_entry_goes_when_the_removal_is_stopped(world, monkeypatch, capsys):
    due(world)
    world.seed()

    def before(fd, name):
        raise OSError(errno.EPERM, "planted")

    monkeypatch.setattr(world.store, "_before_unlink", before)
    assert world.once() == 0 and sdir(world.data).exists()
    assert noted(world) == {}
    assert "kept a session folder, cannot be removed" in the_line(capsys)


def test_cl_the_note_has_a_cap(world, monkeypatch):
    monkeypatch.setattr(engram_state, "CLEANUP_SEEN_MAX", 2)
    for sid in ("s1", "s2", "s3"):
        due(world, sid)
    assert world.once() == 0
    assert sorted(noted(world)) == ["s1", "s2"]
    for day in range(1, DATES):
        assert world.once(later=day) == 0
    assert noted(world)["s1"][2] == 6  # an entry that is there is still counted at the cap
    # the two that go make room, and the third, looked at after them, has its first look in the same run
    assert world.once(later=DATES) == 2 and sdir(world.data, "s3").exists()
    assert list(noted(world)) == ["s3"] and noted(world)["s3"][2] == 0


def test_cl_a_note_at_its_cap_with_the_longest_ids_fits(tmp_path):
    entry = next(e for e in engram_state.STATES if e["name"] == SEEN)
    store = StateStore(tmp_path)
    longest = -1.7976931348623157e+308
    value = {"seen": {"%064d" % i: [longest, "f" * 64, 6, 10**6] for i in range(engram_state.CLEANUP_SEEN_MAX)}}
    assert store.write(SEEN, SEAT, value) == "ok"
    assert (tmp_path / "state" / "seat" / (SEEN + ".json")).stat().st_size <= entry["max_bytes"]


@pytest.mark.parametrize("record", [[_entry(TP)], [_entry(TP), _entry(SEEN)],
                                    [_entry(TP), _entry(SEEN, scope="seat", where="old.json")],
                                    [_entry(TP), _entry(SEEN, scope="seat", shape="rows")]],
                         ids=["absent", "mind", "old-path", "rows"])
def test_cl_a_list_without_the_note_removes_nothing(world, capsys, record):
    due(world, age=400)
    store = StateStore(world.data, states=record)
    assert store.cleanup("zzzz", now=world.now) == 0 and sdir(world.data).exists()
    assert "no note state in the list" in the_line(capsys)


# -- the cases of the design, with real time and the seat's clock kept apart

EPOCH_DAY = 19700


class Days:
    """A seat whose clock is off by `off` days. Time is in days; a folder is one state file with its
    transcript. A start writes its session's record at the clock and then runs cleanup."""

    def __init__(self, tmp_path, last):
        self.world = World(tmp_path, states=[_entry(TP), NOTE])
        self.off = 0.0
        self.lost = {}
        for sid, at in last.items():
            self._record(sid, self._clock(at + .01))
            self._stamp(self._transcript(sid), self._clock(at))

    def _clock(self, day):
        return (EPOCH_DAY + day) * DAY

    def _transcript(self, sid):
        return self.world.tmp / (sid + ".jsonl")

    def _stamp(self, path, at):
        os.utime(path, (at, at))

    def _record(self, sid, clock):
        path = self._transcript(sid)
        _grow(path)
        self._stamp(path, clock)
        self.world.record(sid, path=str(path))
        top = sdir(self.world.data, sid)
        for base, dirs, files in os.walk(top):
            for n in dirs + files:
                self._stamp(os.path.join(base, n), clock)
        self._stamp(top, clock)

    def setoff(self, off):
        self.off = off

    def speak(self, real, sid):
        """A new word in an open session: the transcript only."""
        if sdir(self.world.data, sid).exists():
            _grow(self._transcript(sid))
            self._stamp(self._transcript(sid), self._clock(real + self.off))

    def start(self, real, sid="x"):
        clock = self._clock(real + self.off)
        self._record(sid, clock)
        there = set(os.listdir(self.world.data / "state" / "minds"))
        self.world.store.cleanup(sid, now=clock)
        for gone in there - set(os.listdir(self.world.data / "state" / "minds")):
            self.lost.setdefault(gone, real)


def _starts(*days):
    return [("start", d) for d in days]


def _daily(a, b):
    return _starts(*[a + i + .3 for i in range(int(b - a))])


_QUIET_A = {"a": 99.9}
_FLAP = ([("setoff", 15)] + _starts(100)
         + [z for i in range(8) for z in [("setoff", 25 if i % 2 == 0 else 15)] + _starts(100.01 + i / 100)])

# (steps, the day on which `a` is removed, or None when it stays)
CASES = {
    "quiet-daily": ({"a": 80}, _daily(100, 112), 107),
    "quiet-weekly": ({"a": 80}, _starts(*range(100, 170, 7)), 149),
    "one-start-15-days-ahead": (_QUIET_A, [("setoff", 15)] + _starts(100) + [("setoff", 0)] + _starts(100.1)
                                + [("speak", 101, "a")] + _daily(102, 110), None),
    "back-after-20-days-resumed-day-3": ({"a": 80}, _daily(100, 103) + [("start", 103.5, "a")] + _daily(104, 112),
                                         None),
    "L4-resumed-day-8": ({"a": 80}, _daily(100, 108) + [("start", 108.5, "a")] + _daily(109, 112), "lost"),
    "L1-clock-stays-ahead": (_QUIET_A, [("setoff", 15)] + _daily(100, 109), "lost"),
    # Dates of a wrong clock count on when the clock is right again and past them (day 100 + 15 is 115).
    "L1-seven-wrong-dates-then-right": (_QUIET_A, [("setoff", 15)] + _daily(100, 107) + [("setoff", 0)]
                                        + _starts(122.5), 122),
    "L1-six-wrong-dates-then-two-right": (_QUIET_A, [("setoff", 15)] + _daily(100, 106) + [("setoff", 0)]
                                          + _starts(122.5, 123.5), 123),
    "seven-wrong-dates-then-right-before-them": (_QUIET_A, [("setoff", 15)] + _daily(100, 107) + [("setoff", 0)]
                                                 + _starts(115.5, 120.5), None),
    "L2-two-wrong-clocks": (_QUIET_A, [("setoff", 15)] + _starts(100) + [("setoff", 25)] + _starts(100.03), None),
    "L3-one-wrong-start-then-off": (_QUIET_A, [("setoff", 15)] + _starts(100) + [("setoff", 0)]
                                    + _starts(123, 123.1), None),
    "N1-quiet-20-then-off-10": ({"a": 80}, _starts(100, 110), None),
    "N2-one-start-a-week": ({"a": 85}, _starts(100, 107), None),
    "N3-clock-8-behind-then-right": ({"a": 75}, [("setoff", -8)] + _starts(100) + [("setoff", 0)] + _starts(100.04),
                                     None),
    # The word changes the transcript, so the count starts over on day 107; removed 7 dates later.
    "N4-spoke-with-clock-30-behind": ({"a": 80}, _daily(100, 106) + [("setoff", -30), ("speak", 106.5, "a"),
                                      ("setoff", 0)] + _daily(107, 117), 114),
    # Used on day 100 by a clock 30 days behind: due at once, so only the wait is left.
    "L5-used-with-clock-30-behind-then-right": ({"a": 80}, [("setoff", -30), ("speak", 100, "a"), ("setoff", 0)]
                                                + _daily(100, 112), 107),
    "N5-clock-jumps": (_QUIET_A, _FLAP, None),
}


@pytest.mark.parametrize("case", CASES)
def test_cl_the_cases_of_the_design(tmp_path, case):
    last, steps, want = CASES[case]
    seat = Days(tmp_path, last)
    for step, *args in steps:
        getattr(seat, step)(*args)
    if want is None:
        assert "a" not in seat.lost and sdir(seat.world.data, "a").exists()
    elif want == "lost":  # a named limit
        assert "a" in seat.lost
    else:
        assert int(seat.lost["a"]) == want


# ---------------------------------------------------------------- the transcript path of any mind

PSID, PAID, PAID2 = "0a1b2c3d-made-up-session", "a0123456789abcdef", "afedcba9876543210"
CLAUDE, OTHERS = "claude-code", ["codex", None]


class Project:
    """A made-up project folder, laid out as the measured hook payloads have it. No file is made: the
    function looks at no file."""

    def __init__(self, root, sid=PSID):
        self.sid = sid
        self.folder = Path(os.path.realpath(root)) / "projects" / "a-project"
        self.folder.mkdir(parents=True)
        self.main = str(self.folder / (sid + ".jsonl"))
        self.base = self.folder / sid

    def own(self, aid=PAID):
        return str(self.base / "subagents" / ("agent-%s.jsonl" % aid))

    def payload(self, event, agent_id=None, at=None, **extra):
        p = {"session_id": self.sid, "transcript_path": self.main, "hook_event_name": event}
        if agent_id is not None:
            p["agent_id"] = agent_id
            p["agent_type"] = "inner"
        if at is not None:
            p["agent_transcript_path"] = at
        p.update(extra)
        return p


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


def path_of(payload, harness=CLAUDE):
    return engram_state.transcript_path_of(payload, harness)


# (event, extra fields) of a main mind: a start of each measured source and the events around a helper
MAIN_SHAPES = [("SessionStart", {"source": "startup"}), ("SessionStart", {"source": "resume"}),
               ("SessionStart", {"source": "fork"}), ("PreToolUse", {"tool_name": "Agent"}),
               ("PostToolUse", {"tool_name": "Agent"}), ("Stop", {})]


@pytest.mark.parametrize("event,extra", MAIN_SHAPES)
def test_tp_the_main_mind_gets_its_transcript_path(project, capsys, event, extra):
    assert path_of(project.payload(event, **extra)) == project.main
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("event", ["SubagentStart", "PreToolUse", "PostToolUse"])
@pytest.mark.parametrize("aid", [PAID, PAID2], ids=["outer-or-only", "nested-inner"])
def test_tp_a_helper_before_it_stops_gets_its_built_path(project, capsys, event, aid):
    got = path_of(project.payload(event, aid))
    assert got == project.own(aid) and got != project.main
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("aid", [PAID, PAID2], ids=["outer-or-only", "nested-inner"])
def test_tp_a_helper_at_its_stop_gets_its_own_path(project, capsys, aid):
    got = path_of(project.payload("SubagentStop", aid, at=project.own(aid)))
    assert got == project.own(aid) and got != project.main
    assert stderr_lines(capsys) == []


def test_tp_a_nested_helper_call_of_the_agent_tool_gets_the_outer_helpers_path(project):
    assert path_of(project.payload("PreToolUse", PAID, tool_name="Agent")) == project.own(PAID)


def test_tp_the_path_the_harness_gives_comes_before_the_built_one(project):
    other = str(project.base / "subagents" / "elsewhere" / "other-name.jsonl")
    assert path_of(project.payload("SubagentStop", PAID, at=other)) == other


@pytest.mark.parametrize("harness", OTHERS)
def test_tp_codex_shapes(tmp_path, capsys, harness):
    parent = str(tmp_path / "rollout-2026-01-01T00-00-00-parent.jsonl")
    own = str(tmp_path / "rollout-2026-01-01T00-00-01-helper.jsonl")
    base = {"session_id": PSID, "agent_id": PAID}
    for event in ("SubagentStart", "PreToolUse"):
        payload = dict(base, hook_event_name=event, transcript_path=own)
        assert path_of(payload, harness) == own
        assert path_of(dict(payload, agent_transcript_path=None), harness) == own
    stop = dict(base, hook_event_name="SubagentStop", transcript_path=parent, agent_transcript_path=own)
    assert path_of(stop, harness) == own
    assert path_of(dict(stop, transcript_path=None), harness) == own
    # nothing of the helper's own is named here, so the rule's last step gives transcript_path
    assert path_of(dict(stop, agent_transcript_path=None), harness) == parent
    assert path_of(dict(stop, agent_transcript_path=None, transcript_path=None), harness) is None
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("harness", OTHERS)
def test_tp_other_harnesses_get_the_agent_path_as_it_came(project, harness):
    (project.folder.parent / "link").symlink_to(project.folder)
    for at in (str(project.folder.parent / "link" / "x.jsonl"), "/somewhere/else/x.jsonl",
               str(project.base / ".." / "x.jsonl")):
        assert path_of(project.payload("SubagentStop", PAID, at=at), harness) == at


def _not_below(project, case):
    """An `agent_transcript_path` that does not lie strictly below the session's folder."""
    name = "agent-%s.jsonl" % PAID
    if case == "another-session":
        return str(project.folder / "another-session" / "subagents" / name)
    if case == "outside-the-project":
        return str(project.folder.parent / "b-project" / project.sid / "subagents" / name)
    if case == "a-name-that-only-begins-like-it":
        return str(project.folder / (project.sid + "-more") / "subagents" / name)
    if case == "the-base-itself":
        return str(project.base)
    if case == "dot-dot-out":
        return str(project.base / "subagents" / ".." / ".." / name)
    if case == "a-link-that-leads-out":
        outside = project.folder.parent / "outside"
        outside.mkdir()
        (project.base / "subagents").mkdir(parents=True)
        (project.base / "subagents" / "way-out").symlink_to(outside)
        return str(project.base / "subagents" / "way-out" / name)
    return {"relative": "a/" + name, "nul": str(project.base) + "/a\x00b", "number": 5, "empty": "",
            "list": [name]}[case]


@pytest.mark.parametrize("case", ["another-session", "outside-the-project", "a-name-that-only-begins-like-it",
                                  "the-base-itself", "dot-dot-out", "a-link-that-leads-out", "relative", "nul",
                                  "number", "empty", "list"])
def test_tp_an_agent_path_that_does_not_fit_is_not_given(project, capsys, case):
    at = _not_below(project, case)
    assert path_of(project.payload("SubagentStop", PAID, at=at)) == project.own()
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("kind", ["relative", "nul", "missing", "number"])
def test_tp_without_a_usable_transcript_path_a_helper_gets_nothing(project, capsys, kind):
    payload = project.payload("SubagentStop", PAID, at=project.own())
    if kind == "missing":
        del payload["transcript_path"]
    else:
        payload["transcript_path"] = {"relative": "projects/%s.jsonl" % PSID, "number": 5,
                                      "nul": str(project.folder) + "\x00/%s.jsonl" % PSID}[kind]
    assert path_of(payload) is None
    assert stderr_lines(capsys) == []


@pytest.mark.parametrize("ending", ["", ".json", ".jsonl.bak", ".JSONL"])
def test_tp_a_transcript_path_without_the_ending_gives_no_base(project, capsys, ending):
    """(a) would fit a base made from this string, so (a) must be skipped. The name is not the session's
    file name either, so the last step is left."""
    tp = str(project.base) + ending
    at = tp + "/subagents/mine.jsonl"
    assert path_of(dict(project.payload("SubagentStop", PAID, at=at), transcript_path=tp)) == tp
    assert len(stderr_lines(capsys)) == 1


@pytest.mark.parametrize("name", [".jsonl", "..jsonl", "...jsonl"])
def test_tp_a_transcript_name_with_no_session_in_it_gives_no_base(project, capsys, name):
    """Without its ending the string names the project folder or the one above, not a session's folder."""
    tp = str(project.folder / name)
    at = str(project.folder / "another-session" / "subagents" / "mine.jsonl")
    assert path_of(dict(project.payload("SubagentStop", PAID, at=at), transcript_path=tp)) == tp
    assert len(stderr_lines(capsys)) == 1


@pytest.mark.parametrize("harness", [CLAUDE] + OTHERS)
def test_tp_a_main_mind_never_gets_an_agent_path(project, harness):
    payload = project.payload("Stop", at=project.own())
    assert path_of(payload, harness) == project.main
    assert path_of(dict(payload, transcript_path=None), harness) is None


@pytest.mark.parametrize("linked", ["transcript", "agent", "both"])
def test_tp_a_session_folder_reached_through_a_link_fits_and_is_resolved(project, data, linked):
    link = project.folder.parent / "link"
    link.symlink_to(project.folder)
    # a name of its own, so that the built path of the next step cannot pass for it
    want = os.path.join(os.path.dirname(project.own()), "own-%s.jsonl" % PAID)
    payload = project.payload("SubagentStop", PAID, at=want)
    if linked in ("transcript", "both"):
        payload["transcript_path"] = str(link / (PSID + ".jsonl"))
    if linked in ("agent", "both"):
        payload["agent_transcript_path"] = want.replace(str(project.folder), str(link))
    assert path_of(payload) == want
    store = StateStore(data, states=P_STATES)
    record = mdir(data, PSID, "helper-" + PAID) / "transcript-path.json"
    assert store.prepare(payload, CLAUDE, "plain") == Mind(PSID, PAID)
    assert json.loads(record.read_text()) == {"path": want}
    _back(record)
    before = record.stat().st_mtime_ns
    assert store.prepare(payload, CLAUDE, "plain") == Mind(PSID, PAID)
    assert record.stat().st_mtime_ns == before


@pytest.mark.parametrize("harness", [CLAUDE] + OTHERS)
def test_tp_the_last_step_says_so_on_claude_code_only(tmp_path, capsys, harness):
    tp = str(tmp_path / MARKER / "some-other-name.jsonl")
    payload = {"session_id": PSID, "agent_id": PAID, "transcript_path": tp}
    assert path_of(payload, harness) == tp
    lines = stderr_lines(capsys)
    if harness == CLAUDE:
        assert len(lines) == 1 and lines[0].startswith("[engram state] ")
        assert MARKER not in lines[0] and "some-other-name" not in lines[0] and str(tmp_path) not in lines[0]
    else:
        assert lines == []


BAD_PAYLOADS = {
    "bad-agent-id": {"session_id": PSID, "agent_id": "BAD ID"},
    "null-agent-id": {"session_id": PSID, "agent_id": None},
    "unknown-agent-id": {"session_id": PSID, "agent_id": "unknown"},
    "bad-session-id": {"session_id": "../x", "agent_id": PAID},
    "no-session-id": {"agent_id": PAID},
    "none": None, "list": [1], "text": "agent_id", "number": 5,
}


@pytest.mark.parametrize("case", BAD_PAYLOADS)
def test_tp_a_bad_id_or_no_dict_gives_nothing(project, data, case):
    payload = BAD_PAYLOADS[case]
    if isinstance(payload, dict):
        payload = dict(payload, transcript_path=project.main, agent_transcript_path=project.own())
    for harness in [CLAUDE] + OTHERS:
        assert path_of(payload, harness) is None
        assert StateStore(data, states=P_STATES).prepare(payload, harness, "may-lack") is None
    assert os.listdir(data) == []


LONE = "\ud800"


@pytest.mark.parametrize("harness", [CLAUDE] + OTHERS)
@pytest.mark.parametrize("who", ["main", "helper"])
@pytest.mark.parametrize("field", ["transcript_path", "agent_transcript_path"])
def test_tp_a_lone_surrogate_raises_nothing(project, data, field, who, harness):
    payload = project.payload("SubagentStop", PAID if who == "helper" else None, at=project.own())
    payload[field] = str(project.folder) + "/" + LONE + "/" + (PSID + ".jsonl")
    got = path_of(payload, harness)
    if who == "main":
        assert got == payload["transcript_path"]
    elif field == "transcript_path":
        # (a) cannot be checked on Claude Code; the built path follows from the name
        assert got == (payload[field][:-6] + "/subagents/agent-%s.jsonl" % PAID if harness == CLAUDE
                       else project.own())
    else:
        assert got == (project.own() if harness == CLAUDE else payload[field])
    store = StateStore(data, states=P_STATES)
    mind = Mind(PSID, PAID if who == "helper" else None)
    for _ in range(2):
        assert store.prepare(payload, harness, "plain") == mind
    record = mdir(data, PSID, "main" if who == "main" else "helper-" + PAID) / "transcript-path.json"
    assert json.loads(record.read_text()) == {"path": got}


# ---------------------------------------------------------------- prepare

P_STATES = [_entry("transcript-path"), _entry("plain"), _entry("may-lack", without_record="It may."),
            _entry("seat-one", scope="seat"), _entry("old-mind", where="old-mind.json")]


@pytest.fixture
def pstore(data):
    return StateStore(data, states=P_STATES)


def _back(path, days=3):
    at = time.time() - days * 86400
    os.utime(path, (at, at))


def _rec(data, mind="main"):
    return mdir(data, PSID, mind) / "transcript-path.json"


def _start(project, **extra):
    return project.payload("SessionStart", **extra)


def _no_path():
    return {"session_id": PSID}


def test_pr_writes_the_record_of_a_main_mind(project, data, pstore, capsys):
    assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)
    assert json.loads(_rec(data).read_text()) == {"path": project.main}
    assert not (mdir(data, PSID) / "plain.json").exists()
    assert stderr_lines(capsys) == []


def test_pr_writes_the_record_of_a_helper_in_its_own_folder(project, data, pstore):
    payload = project.payload("SubagentStop", PAID, at="/somewhere/else/x.jsonl")
    assert pstore.prepare(payload, CLAUDE, "plain") == Mind(PSID, PAID)
    assert json.loads(_rec(data, "helper-" + PAID).read_text()) == {"path": project.own()}
    assert not _rec(data).exists()


def test_pr_the_harness_word_reaches_the_path(project, data, pstore):
    payload = project.payload("SubagentStop", PAID, at="/somewhere/else/x.jsonl")
    assert pstore.prepare(payload, "codex", "plain") == Mind(PSID, PAID)
    assert json.loads(_rec(data, "helper-" + PAID).read_text()) == {"path": "/somewhere/else/x.jsonl"}


def test_pr_a_right_record_keeps_its_time(project, data, pstore):
    pstore.prepare(_start(project), CLAUDE, "plain")
    _back(_rec(data))
    before = (_rec(data).stat().st_mtime_ns, _rec(data).stat().st_ino)
    assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)
    assert (_rec(data).stat().st_mtime_ns, _rec(data).stat().st_ino) == before


def test_pr_a_right_record_needs_no_lock(project, data, pstore):
    pstore.prepare(_start(project), CLAUDE, "plain")
    with Holder(mdir(data, PSID) / "transcript-path.lock"):
        assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)


@pytest.mark.parametrize("old", ['{"path": "/another/path.jsonl"}', "{bad", "[1]", "{}", '{"path": 5}',
                                 '{"path": "relative"}', "x" * (70 * 1024)],
                         ids=["other", "not-json", "list", "no-path", "number", "relative", "too-large"])
def test_pr_a_different_or_corrupt_record_is_replaced(project, data, pstore, old):
    pstore.prepare(_start(project), CLAUDE, "plain")
    _rec(data).write_text(old)
    assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)
    assert json.loads(_rec(data).read_text()) == {"path": project.main}


@pytest.mark.parametrize("name", ["plain", "may-lack"])
def test_pr_a_good_record_stays_when_the_payload_has_no_path(project, data, pstore, name):
    pstore.prepare(_start(project), CLAUDE, "plain")
    _back(_rec(data))
    before = listing(data)
    mtime = _rec(data).stat().st_mtime_ns
    assert pstore.prepare(_no_path(), CLAUDE, name) == Mind(PSID)
    assert listing(data) == before and _rec(data).stat().st_mtime_ns == mtime


def test_pr_no_path_and_no_record_gives_nothing_unless_the_state_may_lack_one(data, pstore):
    assert pstore.prepare(_no_path(), CLAUDE, "plain") is None
    assert os.listdir(data) == []
    assert pstore.prepare(_no_path(), CLAUDE, "may-lack") == Mind(PSID)
    assert os.listdir(data) == []


@pytest.mark.parametrize("old", ["{bad", "{}", '{"path": "relative"}', '{"path": 5}'])
def test_pr_no_path_and_a_bad_record(project, data, pstore, old):
    pstore.prepare(_start(project), CLAUDE, "plain")
    _rec(data).write_text(old)
    assert pstore.prepare(_no_path(), CLAUDE, "plain") is None
    assert pstore.prepare(_no_path(), CLAUDE, "may-lack") == Mind(PSID)
    assert _rec(data).read_text() == old


def _in_a_thread(fn, seconds=5):
    """`fn()` with a limit: a call that does not end fails the test and does not hang it."""
    out = []
    thread = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    thread.start()
    thread.join(seconds)
    return (not thread.is_alive()), out


@pytest.mark.parametrize("name", ["plain", "may-lack"])
def test_pr_a_record_that_stays_busy_gives_nothing_after_a_short_wait(project, data, pstore, name):
    lock = mdir(data, PSID) / "transcript-path.lock"
    with Holder(lock):
        started = time.monotonic()
        ended, out = _in_a_thread(lambda: pstore.prepare(_start(project), CLAUDE, name))
        took = time.monotonic() - started
    assert ended and out == [None]
    assert 0.18 <= took < 1.5
    assert not _rec(data).exists()


def test_pr_only_busy_is_tried_again(project, pstore, monkeypatch):
    calls = []

    def refuse(name, *a, **k):
        calls.append(name)
        raise engram_state.StateNotWritten(name, "too_large")

    monkeypatch.setattr(pstore, "write", refuse)
    assert pstore.prepare(_start(project), CLAUDE, "plain") is None
    assert calls == ["transcript-path"]


def test_pr_the_wait_is_short():
    """A hook calls prepare inside a turn; the timing test above cannot tell 0.2 s from 1 s on a slow computer."""
    assert engram_state.PREPARE_WAIT_SECONDS == 0.2


def test_pr_a_record_that_is_freed_in_time_gives_the_mind(project, data, pstore):
    lock = mdir(data, PSID) / "transcript-path.lock"
    lock.parent.mkdir(parents=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(0.06, os.close, [fd])
    timer.start()
    try:
        assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)
    finally:
        timer.join()
    assert json.loads(_rec(data).read_text()) == {"path": project.main}


def test_pr_a_record_that_another_writer_made_right_is_left_alone(project, data, pstore):
    lock = mdir(data, PSID) / "transcript-path.lock"
    lock.parent.mkdir(parents=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    seen = []

    def other_writer():
        _rec(data).write_text(json.dumps({"path": project.main}))
        _back(_rec(data))
        seen.append(_rec(data).stat().st_mtime_ns)
        os.close(fd)

    timer = threading.Timer(0.06, other_writer)
    timer.start()
    try:
        assert pstore.prepare(_start(project), CLAUDE, "plain") == Mind(PSID)
    finally:
        timer.join()
    assert [_rec(data).stat().st_mtime_ns] == seen


@pytest.mark.parametrize("name", ["plain", "may-lack"])
def test_pr_an_unreadable_record_gives_nothing(project, data, pstore, name):
    _rec(data).mkdir(parents=True)
    assert pstore.prepare(_start(project), CLAUDE, name) is None
    assert _rec(data).is_dir()


def test_pr_a_record_that_was_unreadable_is_not_written_over(project, data, pstore, monkeypatch):
    """Only the first read fails, so a write after it would work: unreadable alone gives None."""
    pstore.prepare(_start(project), CLAUDE, "plain")
    _rec(data).write_text('{"path": "/another/path.jsonl"}')
    real, calls = engram_state._read_file, []

    def once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise engram_state._Status("unreadable", errno.EIO)
        return real(*a, **k)

    monkeypatch.setattr(engram_state, "_read_file", once)
    assert pstore.prepare(_start(project), CLAUDE, "plain") is None
    assert json.loads(_rec(data).read_text()) == {"path": "/another/path.jsonl"}


def test_pr_an_unreadable_record_is_no_good_record(data, pstore):
    _rec(data).mkdir(parents=True)
    assert pstore.prepare(_no_path(), CLAUDE, "plain") is None
    assert pstore.prepare(_no_path(), CLAUDE, "may-lack") == Mind(PSID)


@pytest.mark.parametrize("name", ["plain", "may-lack"])
def test_pr_a_record_that_cannot_be_written_gives_nothing(project, data, pstore, monkeypatch, name):
    _fail_writing(monkeypatch, ".json")
    assert pstore.prepare(_start(project), CLAUDE, name) is None
    assert not _rec(data).exists()


@pytest.mark.parametrize("name,error", [("unlisted", UndeclaredState), ("seat-one", WrongScope),
                                        ("old-mind", NotMoved)])
def test_pr_a_wrong_name_raises(project, data, pstore, name, error):
    for payload in (_start(project), _no_path(), None):
        with pytest.raises(error):
            pstore.prepare(payload, CLAUDE, name)
    assert os.listdir(data) == []


def test_pr_the_record_is_there_before_the_first_write_of_the_state(project, data, pstore, monkeypatch):
    real, seen = engram_state.atomic_write_text, []

    def look(name, text, **kw):
        if name == "plain.json":
            seen.append(_rec(data).is_file() and json.loads(_rec(data).read_text()))
        return real(name, text, **kw)

    monkeypatch.setattr(engram_state, "atomic_write_text", look)
    mind = pstore.prepare(_start(project), CLAUDE, "plain")
    pstore.write("plain", mind, {"v": 1})
    assert seen == [{"path": project.main}]


def test_pr_the_module_call_uses_the_seats_store(project, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    assert engram_state.prepare(_start(project), CLAUDE, "transcript-path") == Mind(PSID)
    assert json.loads(_rec(home).read_text()) == {"path": project.main}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENGRAM_HOME", "relative-home")
    assert engram_state.prepare(_start(project), CLAUDE, "transcript-path") is None
    assert not (tmp_path / "relative-home").exists()


def test_pr_a_helpers_built_path_that_names_no_file_waits_90_days(tmp_path):
    seat = Days(tmp_path, {})
    project = Project(tmp_path / "harness")
    world = seat.world
    assert world.store.prepare(project.payload("SubagentStart", PAID), CLAUDE, TP) == Mind(PSID, PAID)
    assert not os.path.exists(project.own())
    top = sdir(world.data, PSID)
    for base, dirs, files in os.walk(top):
        for n in dirs + files:
            seat._stamp(os.path.join(base, n), seat._clock(100))
    seat._stamp(top, seat._clock(100))
    assert world.store.cleanup("x", now=seat._clock(100 + 89)) == 0
    assert PSID not in noted(world)
    assert world.store.cleanup("x", now=seat._clock(100 + 91)) == 0
    assert PSID in noted(world)


# ---------------------------------------------------------------- the field `without_record`

def test_without_record_is_shown_in_the_document_like_lost():
    text = engram_state.render_readme([_entry("a-state", lost="L.", without_record="Because of W.")])
    assert "- Without a transcript record: Because of W.\n" in text
    assert "Without a transcript record" not in engram_state.render_readme([_entry("a-state", lost="L.")])


def test_without_record_is_named_by_the_list_module():
    import engram_state_list
    assert "without_record" in engram_state_list.__doc__
