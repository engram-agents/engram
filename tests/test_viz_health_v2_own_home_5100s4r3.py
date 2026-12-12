"""engram#5100 slice 4, round 3 (F7): the own home's `health-snapshots/*.json` and `series.db`.

Both files sit outside `--snapshot-root` (viz's own uid's files, amendment 2 [B]); they stay
own-home reads in this slice, with the same discipline as every other open: `lstat` first (refuse
a symlink, a non-regular file, a link count other than 1), the JSON opened with `O_NOFOLLOW` and
read to a named bound, `series.db` strictly read-only (`mode=ro`, never `immutable`), and every
failure a NAMED state in the view (an `unavailable` key holding a sentence naming the file kind and
the reason), never a silent omission: a view quietly missing own-home data reads as healthy.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import viz_snapshot_fixtures as fx  # noqa: E402

NAME = "5-nap-20260904T120000Z.json"
GOOD = {"measurements": {}, "signal_defs": {}, "scores": {}, "turn": 5, "checkpoint_mode": "nap"}


@pytest.fixture
def hv2(tmp_path):
    from viz.data import health_v2
    home = tmp_path / "home"
    home.mkdir()
    (home / "health-snapshots").mkdir()
    undo = fx.use_own_seat(home, "test")
    yield health_v2, home, home / "health-snapshots"
    undo()


def _good(snap_dir, name=NAME):
    p = snap_dir / name
    p.write_text(json.dumps(GOOD))
    return p


def _named(d, *words):
    assert d["has_snapshot"] is False, d
    assert isinstance(d.get("unavailable"), str) and d["unavailable"], d
    for w in words:
        assert w in d["unavailable"], (w, d)
    assert d["reason"] == d["unavailable"] or d["reason"], d


# --- the JSON files --------------------------------------------------------------------------


def test_a_good_file_still_reads(hv2):
    hv, home, sd = hv2
    _good(sd)
    d = hv.get_health_v2_data("test")
    assert d["has_snapshot"] is True and "unavailable" not in d


def test_a_symlinked_snapshot_file_is_refused_by_name_and_its_target_never_read(hv2, tmp_path):
    hv, home, sd = hv2
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(GOOD))
    os.symlink(str(target), str(sd / NAME))
    _named(hv.get_health_v2_data("test"), "health snapshot file", "symlink")


def test_a_dangling_symlink_is_a_symlink_refusal_not_a_missing_file(hv2, tmp_path):
    hv, home, sd = hv2
    os.symlink(str(tmp_path / "nowhere.json"), str(sd / NAME))
    _named(hv.get_health_v2_data("test"), "symlink")


def test_a_fifo_named_like_a_snapshot_is_refused_without_blocking(hv2):
    hv, home, sd = hv2
    os.mkfifo(str(sd / NAME))
    _named(hv.get_health_v2_data("test"), "health snapshot file", "not a regular file")


def test_a_directory_named_like_a_snapshot_is_refused(hv2):
    hv, home, sd = hv2
    os.mkdir(str(sd / NAME))
    _named(hv.get_health_v2_data("test"), "not a regular file")


def test_a_hard_linked_snapshot_file_is_refused(hv2, tmp_path):
    hv, home, sd = hv2
    p = _good(sd)
    os.link(str(p), str(tmp_path / "second-name.json"))
    _named(hv.get_health_v2_data("test"), "health snapshot file", "2 links")


def test_the_read_is_bounded_and_the_bound_is_a_named_constant(hv2, monkeypatch):
    hv, home, sd = hv2
    p = _good(sd)
    size = os.path.getsize(p)
    assert hv.MAX_OWN_JSON_BYTES == 8 * 1024 * 1024
    monkeypatch.setattr(hv, "MAX_OWN_JSON_BYTES", size)  # exactly at the bound: read
    assert hv.get_health_v2_data("test")["has_snapshot"] is True
    monkeypatch.setattr(hv, "MAX_OWN_JSON_BYTES", size - 1)  # one byte over: refused, named
    d = hv.get_health_v2_data("test")
    _named(d, "health snapshot file", "bound")
    assert str(size - 1) in d["unavailable"]


def test_the_read_is_bounded_even_when_the_file_grows_after_the_lstat(hv2, monkeypatch):
    """The lstat size said fine; the file then grew. The read itself stops at the bound + 1."""
    hv, home, sd = hv2
    p = _good(sd)
    monkeypatch.setattr(hv, "MAX_OWN_JSON_BYTES", os.path.getsize(p) + 10)
    real = os.open

    def growing(path, flags, *a, **k):
        if str(path) == str(p):
            with open(p, "a") as f:
                f.write(" " * 64)
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", growing)
    _named(hv.get_health_v2_data("test"), "bound")


def test_the_read_loop_itself_stops_at_the_bound_when_the_file_grows_after_the_fstat(
        hv2, monkeypatch):
    """R-sugg-1: the cell above grows the file BEFORE the open, so the `fstat` size check catches
    it and the read loop's own bound is never exercised. Here the file grows AFTER the `fstat`
    (the size check has already passed): the loop must still read no more than the bound + 1
    bytes in total, however many bytes the file now holds. The spy records what `os.read` returned."""
    hv, home, sd = hv2
    p = _good(sd)
    limit = os.path.getsize(p) + 10
    monkeypatch.setattr(hv, "MAX_OWN_JSON_BYTES", limit)
    real_fstat, real_read = os.fstat, os.read
    grown, got = [], []

    def fstat_then_grow(fd):
        st = real_fstat(fd)
        if not grown and st.st_size == os.path.getsize(p):
            grown.append(True)
            with open(p, "a") as f:
                f.write(" " * 5000)  # far over the bound, after the size check has passed
        return st

    def read(fd, n):
        data = real_read(fd, n)
        if grown:
            got.append(len(data))
        return data

    monkeypatch.setattr(os, "fstat", fstat_then_grow)
    monkeypatch.setattr(os, "read", read)
    d = hv.get_health_v2_data("test")
    assert grown, "the growth hook never ran"
    _named(d, "bound")
    assert sum(got) <= limit + 1, got  # an unbounded read returns every byte the file holds


def test_the_file_is_opened_with_nofollow_and_nonblock(hv2, monkeypatch):
    hv, home, sd = hv2
    p = _good(sd)
    flags = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda path, fl, *a, **k: flags.append((str(path), fl))
                        or real(path, fl, *a, **k))
    hv.get_health_v2_data("test")
    mine = [fl for path, fl in flags if path == str(p)]
    assert mine and all(fl & os.O_NOFOLLOW and fl & os.O_NONBLOCK for fl in mine), mine


def test_a_file_swapped_for_a_symlink_between_the_lstat_and_the_open_is_refused(
        hv2, tmp_path, monkeypatch):
    hv, home, sd = hv2
    p = _good(sd)
    target = tmp_path / "other.json"
    target.write_text(json.dumps(GOOD))
    real = os.open

    def swap(path, flags, *a, **k):
        if str(path) == str(p):
            os.unlink(p)
            os.symlink(str(target), str(p))
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", swap)
    _named(hv.get_health_v2_data("test"), "health snapshot file")


def test_a_failure_to_read_is_a_named_state_not_a_silent_omission(hv2, monkeypatch):
    hv, home, sd = hv2
    p = _good(sd)
    real = os.open

    def deny(path, flags, *a, **k):
        if str(path) == str(p):
            raise PermissionError(13, "Permission denied")
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", deny)
    _named(hv.get_health_v2_data("test"), "health snapshot file", "Permission denied")


def test_a_corrupt_file_and_a_non_object_are_named_states(hv2):
    hv, home, sd = hv2
    p = sd / NAME
    p.write_text("not json {{")
    _named(hv.get_health_v2_data("test"), "health snapshot file", "parse")
    p.write_text("[1, 2, 3]")
    _named(hv.get_health_v2_data("test"), "health snapshot file")


def test_a_directory_that_cannot_be_listed_is_not_reported_as_having_no_snapshots(
        hv2, monkeypatch):
    hv, home, sd = hv2
    _good(sd)
    real = os.listdir

    def deny(path="."):
        if str(path) == str(sd):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", deny)
    d = hv.get_health_v2_data("test")
    _named(d, "health-snapshots", "cannot be listed", "Permission denied")
    assert "no snapshot files" not in d["reason"]


def test_the_two_plain_empty_states_keep_their_own_words(hv2):
    hv, home, sd = hv2
    assert "no snapshot files yet" in hv.get_health_v2_data("test")["reason"]
    os.rmdir(sd)
    assert "No health-snapshots directory yet" in hv.get_health_v2_data("test")["reason"]


# --- series.db -------------------------------------------------------------------------------


def _series_db(sd):
    p = sd / "series.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (x)")
    c.commit()
    c.close()
    return p


def test_series_db_is_opened_strictly_read_only_and_never_immutable(hv2, monkeypatch):
    hv, home, sd = hv2
    p = _series_db(sd)
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen.append(str(a[0])) or real(*a, **k))
    hv.get_health_v2_series("test")
    mine = [s for s in seen if "series.db" in s]
    assert mine, seen
    assert all("mode=ro" in s and "immutable" not in s for s in mine), mine


def _named_series(d, *words):
    assert isinstance(d.get("unavailable"), str) and d["unavailable"], d
    assert "error" in d and d.get("reason"), d
    for w in words:
        assert w in d["unavailable"], (w, d)


def test_a_symlinked_series_db_is_refused_by_name(hv2, tmp_path):
    hv, home, sd = hv2
    real = _series_db(sd)
    os.rename(real, tmp_path / "moved.db")
    os.symlink(str(tmp_path / "moved.db"), str(sd / "series.db"))
    _named_series(hv.get_health_v2_series("test"), "series.db", "symlink")


def test_a_dangling_symlinked_series_db_is_a_symlink_refusal_not_no_series_store(hv2, tmp_path):
    hv, home, sd = hv2
    os.symlink(str(tmp_path / "nowhere.db"), str(sd / "series.db"))
    _named_series(hv.get_health_v2_series("test"), "series.db", "symlink")


def test_a_non_regular_series_db_is_refused_by_name(hv2):
    hv, home, sd = hv2
    os.mkfifo(str(sd / "series.db"))
    _named_series(hv.get_health_v2_series("test"), "series.db", "not a regular file")


def test_a_hard_linked_series_db_is_refused_by_name(hv2, tmp_path):
    hv, home, sd = hv2
    os.link(str(_series_db(sd)), str(tmp_path / "second.db"))
    _named_series(hv.get_health_v2_series("test"), "series.db", "2 links")


def test_a_series_db_that_cannot_be_inspected_is_a_named_state(hv2, monkeypatch):
    hv, home, sd = hv2
    _series_db(sd)
    real = os.lstat

    def deny(path, *a, **k):
        if str(path).endswith("series.db"):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)

    monkeypatch.setattr(os, "lstat", deny)
    _named_series(hv.get_health_v2_series("test"), "series.db", "Permission denied")


def test_a_missing_series_db_keeps_its_own_state(hv2):
    hv, home, sd = hv2
    d = hv.get_health_v2_series("test")
    assert d["reason"] == "no_db" and "unavailable" not in d
