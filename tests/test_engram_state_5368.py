"""The state list and the state module (engram 5368, PR 1a).

The contract cells (C1 to C11), the security cells (S1 to S6, without the two S6 rows
that belong to the guard PR and the S5 rows that belong to the cleanup PR) and the README cell. Every test works in a temporary data directory.
"""

import ast
import contextlib
import errno
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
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
