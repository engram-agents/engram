"""Contract tests for #4766: the strict reader of the seat stamp. What it cannot read or trust is STALE, with a reason."""

import json
import os
import resource
import stat
import subprocess
import sys

import pytest

import engram_seat_stamp as s

T = 1_800_000_000.0
GOOD = {"v": 1, "state": "awake", "written_at": T, "cadence_s": 300, "return_by": None, "by": "stop", "session": "main-1"}


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir(mode=0o700)
    (tmp_path / "state" / "seat").mkdir(mode=0o700)
    return tmp_path


def put(home, data=None, mode=0o600):
    path = home / "state" / "seat" / "seat-stamp.json"
    path.write_bytes(json.dumps(GOOD).encode() if data is None else data)
    path.chmod(mode)
    return path


def test_a_good_stamp_is_fresh_and_ages(home):
    put(home)
    assert s.load(str(home)) == (GOOD, None)
    assert s.status(str(home), T + 600) == (False, "awake")
    assert s.status(str(home), T + 601)[0] is True


def test_nothing_there_is_stale_at_every_level(tmp_path):
    for made in (None, "state", "state/seat"):
        if made:
            (tmp_path / made).mkdir(mode=0o700)
        assert s.status(str(tmp_path), T) == (True, "no stamp")
    assert s.status(str(tmp_path / "gone"), T) == (True, "no stamp")


@pytest.mark.parametrize("data", [b"", b"{", b"[]", b"null", b"7", b"[" * 4000, b"\xff\xfe", b"{}",
                                  json.dumps({**GOOD, "written_at": float("nan")}).encode()])
def test_what_is_not_a_stamp_is_malformed(home, data):
    put(home, data)
    stale, why = s.status(str(home), T)
    assert stale is True and why.startswith("malformed: ")


def test_the_size_limit_is_exact(home):
    text = json.dumps(GOOD).encode()
    put(home, text.ljust(4096))
    assert s.status(str(home), T) == (False, "awake")
    put(home, text.ljust(4097))
    assert s.status(str(home), T) == (True, "too large")


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o602, 0o610, 0o601])
def test_a_file_others_can_touch_is_stale_and_stays_as_it_is(home, mode):
    path = put(home, mode=mode)
    assert s.status(str(home), T) == (True, "the file is not owner-only")
    assert path.stat().st_mode & 0o777 == mode


@pytest.mark.parametrize("folder", ["state", "state/seat"])
@pytest.mark.parametrize("mode", [0o750, 0o705, 0o770, 0o701])
def test_a_folder_others_can_enter_is_stale_and_stays_as_it_is(home, folder, mode):
    put(home)
    (home / folder).chmod(mode)
    assert s.status(str(home), T) == (True, "unreadable: the folder is not owner-only")
    assert (home / folder).stat().st_mode & 0o777 == mode


def test_another_owner_is_stale(home, monkeypatch):
    put(home)
    monkeypatch.setattr(s.os, "geteuid", lambda: os.getuid() + 1)
    assert s.status(str(home), T)[0] is True


@pytest.mark.parametrize("link", ["state", "state/seat", "state/seat/seat-stamp.json"])
def test_no_link_is_followed_below_the_data_directory(home, link):
    put(home)
    real = home / "elsewhere"
    (home / link).rename(real)
    (home / link).symlink_to(real)
    stale, why = s.status(str(home), T)
    assert stale is True and why.startswith("unreadable: ")


def test_the_data_directory_itself_may_be_a_link(home, tmp_path_factory):
    put(home)
    link = tmp_path_factory.mktemp("l") / "home"
    link.symlink_to(home)
    assert s.status(str(link), T) == (False, "awake")


def test_a_second_name_of_the_file_is_stale(home):
    os.link(put(home), home / "second")
    assert s.status(str(home), T) == (True, "not one regular file")


def test_a_pipe_does_not_hang_the_reader(home):
    os.mkfifo(home / "state" / "seat" / "seat-stamp.json", 0o600)
    code = "import sys, engram_seat_stamp as s; print(s.status(sys.argv[1], 1.0))"
    done = subprocess.run([sys.executable, "-c", code, str(home)], capture_output=True, text=True, timeout=20,
                          env={**os.environ, "PYTHONPATH": os.path.dirname(s.__file__)})
    assert done.stdout.strip() == "(True, 'not one regular file')", done.stderr


def test_a_folder_in_the_place_of_the_file_is_stale(home):
    (home / "state" / "seat" / "seat-stamp.json").mkdir(mode=0o700)
    assert s.status(str(home), T)[0] is True


def test_no_descriptor_is_left_open(home):
    def count():
        return len(os.listdir("/proc/self/fd"))
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("no /proc on this platform")
    path = put(home)
    before = count()
    for _ in range(20):
        s.status(str(home), T)
    path.chmod(0o644)
    for _ in range(20):
        s.status(str(home), T)
    (home / "state" / "seat").chmod(0o750)
    for _ in range(20):
        s.status(str(home), T)
    assert count() == before


def test_a_deep_file_that_the_parser_gives_up_on_is_malformed(home, monkeypatch):
    def deep(text):
        raise RecursionError
    put(home)
    monkeypatch.setattr(s.json, "loads", deep)
    assert s.status(str(home), T) == (True, "malformed: not JSON")


def test_the_reader_leaves_a_stricter_mode_alone(home):
    path = put(home, mode=0o400)
    assert s.status(str(home), T) == (False, "awake")
    assert path.stat().st_mode & 0o777 == 0o400


def test_a_file_of_another_owner_is_stale(home, monkeypatch):
    """The folder is the seat's own, only the file is not."""
    put(home)
    real = os.fstat

    def fstat(fd):
        st = real(fd)
        return os.stat_result((*st[:4], st.st_uid + 1, *st[5:10])) if stat.S_ISREG(st.st_mode) else st
    monkeypatch.setattr(os, "fstat", fstat)
    assert s.status(str(home), T) == (True, "the file is not owner-only")


def test_a_huge_file_is_not_read_whole(home):
    path = put(home)
    os.truncate(path, 1 << 33)  # sparse
    module = s.__file__
    done = subprocess.run([sys.executable, module, str(home)], capture_output=True, text=True, timeout=60,
                          preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30)))
    assert (done.returncode, done.stdout, done.stderr) == (1, "STALE: too large\n", "")


def test_a_folder_in_place_of_the_stamp_leaves_nothing_open(home):
    (home / "state" / "seat" / "seat-stamp.json").mkdir(mode=0o700)
    before = len(os.listdir("/dev/fd"))
    for _ in range(5):
        assert s.status(str(home), T)[0] is True
    assert len(os.listdir("/dev/fd")) == before
