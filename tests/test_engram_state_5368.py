"""The state list and the state module (engram 5368, PR 1a).

The contract cells (C1 to C11), the security cells (S1 to S6, without the two S6 rows that
belong to the guard PR) and the README cell. Every test works in a temporary data directory.
No test sleeps and then expects a later wall-clock second: file times are set with os.utime
and cleanup takes the clock as a parameter.
"""

import ast
import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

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

DAY = 86400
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
    _entry("pins", starts_from="seat-pins"),
    _entry("rebuilt", rebuild="from_test"),
    _entry("transcript-path"),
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
    fcntl.flock(fd, fcntl.LOCK_EX)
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
ENTRY_OPTIONAL = {"max_bytes", "on_compact", "starts_from", "on_corrupt", "rebuild", "why"}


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


def test_real_list_is_well_formed_and_nothing_has_moved():
    states = _literal_list()
    assert check_list(states, engram_state.REBUILDERS) == []
    assert [e["name"] for e in states if e["where"] == "state/"] == []


def test_test_list_is_well_formed():
    assert check_list(STATES, REBUILDERS) == []


@pytest.mark.parametrize("bad", [
    _entry("x", extra=1), _entry("X"), _entry("x", scope="both"), _entry("x", shape="db"),
    _entry("x", sensitive=False), _entry("x", scope="seat", on_compact="clear"),
    _entry("x", rebuild="nothing"), _entry("x", grows="maybe"), _entry("x", starts_from="x"),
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
        engram_state.append("shown", M, {})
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
        for call in (lambda **k: store.write("recall", mind, {}, **k),
                     lambda **k: store.update("recall", mind, lambda v: v, **k)):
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

NOW = 1_800_000_000.0


def age(root, days, now=NOW):
    t = now - days * DAY
    for base, dirs, files in os.walk(root, topdown=False):
        for n in files + dirs:
            os.utime(os.path.join(base, n), (t, t), follow_symlinks=False)
    os.utime(root, (t, t))


def quiet(store, data, tmp_path, sid="old1", transcript_days=20):
    mind = Mind(sid)
    store.write("recall", mind, {"a": 1})
    store.append("shown", mind, {"a": 1})
    store.write("recall", Mind(sid, "h1"), {"a": 1})
    t = tmp_path / ("transcript-%s.jsonl" % sid)
    t.write_text("x")
    os.utime(t, (NOW - transcript_days * DAY,) * 2)
    store.write("transcript-path", mind, {"path": str(t)})
    root = data / "state" / "minds" / sid
    age(root, 20)
    return root


def test_s5_a_quiet_folder_with_every_known_file_is_removed(store, data, tmp_path, capsys):
    root = quiet(store, data, tmp_path)
    d = root / "main"
    (d / "recall.json").write_bytes(b"bad")
    store.write("recall", Mind("old1"), {"b": 2})
    proc = child(KILLED_WRITE.replace('Mind("s1")', 'Mind("old1")'), data)
    proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    names = os.listdir(d)
    for suffix in (".json", ".jsonl", ".lock", ".corrupt", ".tmp"):
        assert any(n.endswith(suffix) for n in names), suffix
    age(root, 20)
    capsys.readouterr()
    store.cleanup("s-now", now=NOW)
    assert not root.exists()
    lines = stderr_lines(capsys)
    assert len(lines) == 1 and "old1" not in lines[0]
    assert (data / "state" / "minds").is_dir()


def test_s5_starting_session_is_kept(store, data, tmp_path):
    root = quiet(store, data, tmp_path)
    before = listing(root)
    store.cleanup("old1", now=NOW)
    assert listing(root) == before


@pytest.mark.parametrize("case", [
    "file13", "transcript13", "unknown_file", "unknown_temp", "bad_session_name", "bad_helper_name",
    "clock_earlier", "transcript_future", "transcript_gone", "transcript_bad", "fifo", "subfolder", "file_at_session_level",
])
def test_s5_any_doubt_keeps_the_folder(store, data, tmp_path, capsys, case):
    days = {"transcript13": 13, "transcript_future": -1}.get(case, 20)
    root = quiet(store, data, tmp_path, transcript_days=days)
    d = root / "main"
    now = NOW
    if case == "file13":
        os.utime(root / "helper-h1" / "recall.json", (NOW - 13 * DAY,) * 2)
    elif case in ("unknown_file", "unknown_temp"):
        p = d / ("notes.txt" if case == "unknown_file" else "other.json.0123456789abcdef.tmp")
        p.write_text("x")
        os.utime(p, (NOW - 20 * DAY,) * 2)
    elif case == "bad_session_name":
        root.rename(root.parent / "Old1")
        root = root.parent / "Old1"
    elif case == "bad_helper_name":
        (root / "helper-h1").rename(root / "helper-H1")
    elif case == "clock_earlier":
        now = NOW - 21 * DAY
    elif case == "transcript_gone":
        (tmp_path / "transcript-old1.jsonl").unlink()
    elif case == "transcript_bad":
        (d / "transcript-path.json").write_bytes(b"bad")
        os.utime(d / "transcript-path.json", (NOW - 20 * DAY,) * 2)
    elif case == "fifo":
        os.mkfifo(d / "counter.json")
        os.utime(d / "counter.json", (NOW - 20 * DAY,) * 2)
    elif case == "subfolder":
        (d / "sub").mkdir()
        os.utime(d / "sub", (NOW - 20 * DAY,) * 2)
    elif case == "file_at_session_level":
        (root / "recall.json").write_text("{}")
        os.utime(root / "recall.json", (NOW - 20 * DAY,) * 2)
    before = listing(root)
    capsys.readouterr()
    store.cleanup("s-now", now=now)
    assert listing(root) == before
    lines = stderr_lines(capsys)
    if case in ("file13", "transcript13"):
        assert lines == [], "a folder in use is kept without a word"
    elif case != "bad_session_name":
        assert len(lines) == 1 and "kept" in lines[0] and "old1" not in lines[0]
    if case in ("clock_earlier", "transcript_future"):
        # the age rule alone would keep these silently: the line says the clock is in doubt
        assert "newer than the clock" in lines[0]


def test_s5_fourteen_days_is_the_line(store, data, tmp_path):
    kept = quiet(store, data, tmp_path, "keep1", transcript_days=15)
    gone = quiet(store, data, tmp_path, "gone1", transcript_days=15)
    age(kept, 13)
    age(gone, 15)
    store.cleanup("s-now", now=NOW)
    assert kept.exists() and not gone.exists()


def test_s5_another_owner_keeps_the_folder(store, data, tmp_path, monkeypatch):
    root = quiet(store, data, tmp_path)
    before = listing(root)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    store.cleanup("s-now", now=NOW)
    monkeypatch.undo()
    assert listing(root) == before


def test_s5_a_file_touched_after_the_scan_keeps_the_folder(store, data, tmp_path, monkeypatch):
    root = quiet(store, data, tmp_path)
    before = listing(root)
    target = root / "main" / "shown.jsonl"
    monkeypatch.setattr(store, "_after_scan", lambda: os.utime(target, (NOW, NOW)))
    store.cleanup("s-now", now=NOW)
    assert listing(root) == before


def test_s5_each_file_is_checked_again_just_before_its_unlink(store, data, tmp_path, monkeypatch):
    root = quiet(store, data, tmp_path)
    touched = []

    def before_unlink(folder_fd, name):
        if not name.endswith(".lock") and not touched:
            touched.append(name)
            os.utime(name, (NOW, NOW), dir_fd=folder_fd, follow_symlinks=False)

    monkeypatch.setattr(store, "_before_unlink", before_unlink)
    store.cleanup("s-now", now=NOW)
    assert touched
    assert [p for p in root.rglob(touched[0])], "the touched file is still there"


def test_s5_a_link_named_like_a_declared_file_is_removed_not_followed(store, data, tmp_path):
    v = _victim(tmp_path)
    os.utime(v / "recall.json", (NOW - 30 * DAY,) * 2)
    root = quiet(store, data, tmp_path)
    (root / "main" / "counter.json").symlink_to(v / "recall.json")
    age(root, 20)
    before = listing(v)
    store.cleanup("s-now", now=NOW)
    assert not root.exists()
    assert listing(v) == before


def test_s5_a_linked_session_folder_is_not_entered(store, data, tmp_path):
    v = _victim(tmp_path)
    age(v, 30)
    (data / "state" / "minds").mkdir(parents=True)
    (data / "state" / "minds" / "old2").symlink_to(v)
    before = listing(v)
    store.cleanup("s-now", now=NOW)
    assert listing(v) == before
    assert (data / "state" / "minds" / "old2").is_symlink()


def test_s5_a_held_lock_keeps_every_file(store, data, tmp_path, capsys):
    root = quiet(store, data, tmp_path)
    before = listing(root)
    capsys.readouterr()
    with Holder(root / "helper-h1" / "recall.lock"):
        store.cleanup("s-now", now=NOW)
    assert listing(root) == before
    assert len(stderr_lines(capsys)) == 1


def test_s5_a_writer_of_a_state_with_no_lock_file_yet_is_locked_out(store, data, tmp_path, monkeypatch):
    """Data without its lock file: cleanup makes the lock and holds it while it deletes."""
    root = quiet(store, data, tmp_path)
    (root / "main" / "recall.lock").unlink()
    seen = []
    monkeypatch.setattr(store, "_after_scan", lambda: None)

    def before_unlink(folder_fd, name):
        if name == "recall.json" and not seen:
            seen.append(StateStore(data, states=STATES).write("recall", Mind("old1"), {}, best_effort=True))

    monkeypatch.setattr(store, "_before_unlink", before_unlink)
    store.cleanup("s-now", now=NOW)
    assert seen == ["busy"]


def test_s5_empty_old_folder_goes_and_young_one_stays(store, data):
    base = data / "state" / "minds"
    for sid, days in (("e-old", 20), ("e-new", 1)):
        (base / sid / "main").mkdir(parents=True)
        age(base / sid, days)
    store.cleanup("s-now", now=NOW)
    assert sorted(os.listdir(base)) == ["e-new"]


def _many(data, temps):
    d = data / "state" / "minds" / "big" / "main"
    d.mkdir(parents=True)
    for i in range(temps):
        os.close(os.open(d / ("recall.json.%016x.tmp" % i), os.O_WRONLY | os.O_CREAT, 0o600))
    age(data / "state" / "minds" / "big", 20)
    return d


def test_s5_5001_entries_delete_nothing(store, data, tmp_path, capsys):
    d = _many(data, 4999)  # 4999 files, 1 mind folder, 1 session folder
    capsys.readouterr()
    store.cleanup("s-now", now=NOW)
    assert len(os.listdir(d)) == 4999
    lines = stderr_lines(capsys)
    assert len(lines) == 1 and "5001" in lines[0]


def test_s5_5000_entries_are_cleaned(store, data):
    d = _many(data, 4998)
    store.cleanup("s-now", now=NOW)
    assert not d.parent.exists()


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


def test_s5_no_state_folder_is_a_quiet_no_op(store, data, capsys):
    store.cleanup("s-now", now=NOW)
    assert listing(data) == {} and stderr_lines(capsys) == []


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
    store.cleanup("s1", now=NOW)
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
    for e in engram_state.STATES:
        assert "`%s`" % e["name"] in text
