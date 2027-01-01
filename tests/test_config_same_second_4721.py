"""engram#4721 item 1: same-second writers of config.json.

Before the fix, two writers in the same UTC second chose the same stamped backup
name; the second one's exclusive publish raised FileExistsError out of
write_engram_config.  Now the name is chosen again, a bounded number of times.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

STAMP = "20260101T000000Z"


@pytest.fixture
def cio():
    return importlib.import_module("engram_config_io")


@pytest.fixture
def fg(cio):
    return importlib.import_module("engram_file_guard")


def _cfg(tmp_path, data):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(data, indent=2) + "\n")
    return p


def _backups(tmp_path):
    return sorted(x.name for x in tmp_path.iterdir() if ".engram-backup." in x.name and ".partial-" not in x.name)


def test_name_taken_between_choice_and_publish_is_chosen_again(tmp_path, cio, fg, monkeypatch):
    """Deterministic race: a 'concurrent writer' creates the chosen name just before
    the publish.  The write succeeds under the next name and the racer's file is untouched."""
    monkeypatch.setattr(fg, "utc_stamp", lambda: STAMP)
    p = _cfg(tmp_path, {"v": 0})
    real = fg.copy_exclusive
    raced = []

    def racing_copy(src, dst):
        if not raced:
            dst.write_text("racer")
            raced.append(dst.name)
        return real(src, dst)

    monkeypatch.setattr(fg, "copy_exclusive", racing_copy)
    backup = cio.write_engram_config(p, {"v": 1})
    assert json.loads(p.read_text()) == {"v": 1}
    assert backup is not None and backup.name != raced[0]
    assert json.loads(backup.read_text()) == {"v": 0}
    assert (tmp_path / raced[0]).read_text() == "racer"


def test_retry_is_bounded_and_writes_nothing_when_every_name_is_taken(tmp_path, cio, fg, monkeypatch):
    monkeypatch.setattr(fg, "utc_stamp", lambda: STAMP)
    p = _cfg(tmp_path, {"v": 0})
    calls = []

    def always_taken(src, dst):
        calls.append(dst.name)
        raise FileExistsError(dst)

    monkeypatch.setattr(fg, "copy_exclusive", always_taken)
    with pytest.raises(FileExistsError):
        cio.write_engram_config(p, {"v": 1})
    assert len(calls) == cio.BACKUP_NAME_ATTEMPTS
    assert json.loads(p.read_text()) == {"v": 0}


def test_other_errors_are_not_retried(tmp_path, cio, fg, monkeypatch):
    monkeypatch.setattr(fg, "utc_stamp", lambda: STAMP)
    p = _cfg(tmp_path, {"v": 0})
    calls = []

    def broken(src, dst):
        calls.append(dst.name)
        raise PermissionError(dst)

    monkeypatch.setattr(fg, "copy_exclusive", broken)
    with pytest.raises(PermissionError):
        cio.write_engram_config(p, {"v": 1})
    assert len(calls) == 1
    assert json.loads(p.read_text()) == {"v": 0}


def test_eight_threads_in_one_second_all_succeed(tmp_path, cio, fg, monkeypatch):
    """The measured case from the issue: eight writers, one stamp.  None raises, and
    the file ends as one writer's whole content (last-writer-wins)."""
    monkeypatch.setattr(fg, "utc_stamp", lambda: STAMP)
    p = _cfg(tmp_path, {"v": 0})
    barrier = threading.Barrier(8)
    errors = []

    def writer(i):
        try:
            barrier.wait()
            cio.write_engram_config(p, {"v": i})
        except BaseException as exc:  # noqa: BLE001 - recorded and asserted below
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(1, 9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a writer hung"
    assert errors == []
    assert json.loads(p.read_text())["v"] in range(1, 9)
    assert 1 <= len(_backups(tmp_path)) <= cio.BACKUP_KEEP


def test_stale_caller_dropping_a_new_top_level_key_is_refused(tmp_path, cio, fg, monkeypatch):
    """The bound the docstring states: the shrink check re-reads the file inside the
    call, so a stale view that lacks a top-level key another writer added is refused,
    and the other writer's file stays as it is."""
    monkeypatch.setattr(fg, "utc_stamp", lambda: STAMP)
    p = _cfg(tmp_path, {"v": 0})
    stale = json.loads(p.read_text())          # writer B reads
    cio.write_engram_config(p, {"v": 0, "added": 1})  # writer A adds a top-level key
    stale["v"] = 2
    with pytest.raises(cio.ConfigShrinkError):
        cio.write_engram_config(p, stale)        # B writes its stale view
    assert json.loads(p.read_text()) == {"v": 0, "added": 1}
