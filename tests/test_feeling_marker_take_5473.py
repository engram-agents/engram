"""The feeling-nudge marker is taken in one step and can be put back (#5473, part of #2652).

A marker that no code wrote this way (a list, a number, a text that is no UTF-8) used to make the take raise and
stay on disk, so every later feeling report failed too. It is removed and counts as no marker.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import threading
from pathlib import Path

import pytest

import engram_core as core

TURN = 3


@pytest.fixture
def marker(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(core, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(core, "FEELING_NUDGE_MARKER", tmp_path / "feeling-nudge-active.json")
    (tmp_path / "config.json").write_text(json.dumps({"memory": {"current_turn": TURN}}), encoding="utf-8")
    return tmp_path / "feeling-nudge-active.json"


def _good(source="post_compact", turn=TURN, **more) -> bytes:
    return json.dumps({"source": source, "fired_at_turn": turn, "ttl_turns": 5, **more}).encode()


def _left(marker) -> list:
    """Every file of the home whose name starts with the marker's name."""
    return sorted(p.name for p in marker.parent.iterdir() if p.name.startswith(marker.name))


DAMAGED = [
    ("list", b"[]"),
    ("text", b'"x"'),
    ("number", b"5"),
    ("null", b"null"),
    ("source_list", json.dumps({"source": ["post_compact"]}).encode()),
    ("source_dict", json.dumps({"source": {"a": 1}}).encode()),
    ("source_number", json.dumps({"source": 5}).encode()),
    ("turn_text", _good(turn="3")),
    ("turn_float", _good(turn=3.0)),
    ("turn_bool", _good(turn=True)),
    ("turn_null", _good(turn=None)),
    ("ttl_text", json.dumps({"source": "post_compact", "fired_at_turn": TURN, "ttl_turns": "5"}).encode()),
    ("ttl_bool", json.dumps({"source": "post_compact", "fired_at_turn": TURN, "ttl_turns": True}).encode()),
    ("not_utf8", b"\xff\xfe\x00"),
    ("bad_json", b"{bad"),
    ("deep", b"[" * 100000),
]


@pytest.mark.parametrize("raw", [r for _, r in DAMAGED], ids=[n for n, _ in DAMAGED])
def test_a_damaged_marker_is_removed_and_counts_as_none(marker, raw):
    marker.write_bytes(raw)
    assert core._read_and_clear_feeling_nudge() is None
    assert _left(marker) == []


@pytest.mark.parametrize("raw", [r for _, r in DAMAGED], ids=[n for n, _ in DAMAGED])
def test_a_damaged_marker_gives_no_bytes_to_put_back(marker, raw):
    marker.write_bytes(raw)
    assert core._take_feeling_nudge() == (None, None)
    assert _left(marker) == []


@pytest.mark.parametrize("raw", [_good(turn=TURN - 6), _good(source="stop_hook"), _good(source="")],
                         ids=["expired", "unknown_source", "empty_source"])
def test_an_expired_or_unknown_marker_is_removed_and_gives_no_bytes(marker, raw):
    marker.write_bytes(raw)
    assert core._take_feeling_nudge() == (None, None)
    assert _left(marker) == []


def test_a_good_marker_gives_its_source_and_its_bytes_and_is_gone(marker):
    raw = _good("nap_checkpoint", extra="kept é")
    marker.write_bytes(raw)
    assert core._take_feeling_nudge() == ("nap_checkpoint", raw)
    assert _left(marker) == []
    assert core._take_feeling_nudge() == (None, None)


def test_a_marker_exactly_at_its_lifetime_is_still_taken(marker):
    """Wrong build: `>=` in the expiry rule."""
    raw = _good(turn=TURN - 5)
    marker.write_bytes(raw)
    assert core._take_feeling_nudge() == ("post_compact", raw)


@pytest.mark.parametrize("config", ["{torn", '{"memory": {"current_turn": null}}', '{"memory": {"current_turn": "3"}}'],
                         ids=["torn", "null_turn", "text_turn"])
def test_a_turn_that_cannot_be_read_leaves_the_marker(marker, config):
    """Wrong build: the turn read, or first used, after the file is gone: nothing is left to put back."""
    raw = _good()
    marker.write_bytes(raw)
    (marker.parent / "config.json").write_text(config, encoding="utf-8")
    with pytest.raises((ValueError, TypeError)):
        core._take_feeling_nudge()
    assert marker.read_bytes() == raw and _left(marker) == [marker.name]


def test_a_turn_with_a_fraction_part_is_a_number(marker):
    """The body takes such a turn. Wrong build: only a whole number accepted, so the report fails."""
    raw = _good()
    marker.write_bytes(raw)
    (marker.parent / "config.json").write_text(json.dumps({"memory": {"current_turn": float(TURN)}}), encoding="utf-8")
    assert core._take_feeling_nudge() == ("post_compact", raw)


def test_without_a_marker_the_turn_is_not_read(marker, monkeypatch):
    """Wrong build: a call with no marker that fails because of the turn."""
    monkeypatch.setattr(core, "_get_current_turn", lambda: pytest.fail("the turn was read"))
    assert core._take_feeling_nudge() == (None, None)


def test_the_old_name_gives_the_source_alone(marker):
    marker.write_bytes(_good("dream_review"))
    assert core._read_and_clear_feeling_nudge() == "dream_review"
    assert _left(marker) == []


def test_two_takers_of_one_marker_one_gets_it(marker, monkeypatch):
    """Both takers are held at the read, so both have passed any look at the marker before either removes it.
    Wrong build: a read followed by a remove."""
    marker.write_bytes(_good())
    barrier = threading.Barrier(2, timeout=10)
    real = Path.read_bytes

    def held(self):
        data = real(self)
        if self.name.startswith(marker.name):
            try:
                barrier.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
        return data

    monkeypatch.setattr(Path, "read_bytes", held)
    got: list = []
    threads = [threading.Thread(target=lambda: got.append(core._take_feeling_nudge()[0])) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert sorted(got, key=repr) == sorted(["post_compact", None], key=repr), got


def test_put_back_writes_the_same_bytes_and_leaves_no_temp_file(marker):
    raw = _good(extra="é") + b"\n"
    core._put_back_feeling_nudge(raw)
    assert marker.read_bytes() == raw
    assert _left(marker) == [marker.name]


def test_put_back_never_overwrites_a_newer_marker(marker):
    newer = _good("dream_review")
    marker.write_bytes(newer)
    core._put_back_feeling_nudge(_good("post_compact"))
    assert marker.read_bytes() == newer
    assert _left(marker) == [marker.name]


def test_put_back_is_never_seen_half_written(marker, monkeypatch):
    """At the moment the marker's name appears, its content is already complete. Wrong build: write to the name."""
    raw = _good()
    real, seen = os.link, []

    def link(src, dst):
        seen.append((Path(src).read_bytes(), Path(dst).exists()))
        return real(src, dst)

    monkeypatch.setattr(os, "link", link)
    core._put_back_feeling_nudge(raw)
    assert seen == [(raw, False)] and marker.read_bytes() == raw, seen


def test_put_back_without_hard_links_loses_the_nudge_and_says_so(marker, monkeypatch, caplog):
    def link(src, dst):
        raise OSError(errno.EPERM, "SENTINEL-path-text", str(dst))

    monkeypatch.setattr(os, "link", link)
    with caplog.at_level(logging.WARNING):
        core._put_back_feeling_nudge(_good(extra="SENTINEL-content"))
    assert _left(marker) == []
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "PermissionError" in said and "SENTINEL" not in said and str(marker.parent) not in said, said


def test_put_back_never_raises_when_the_home_is_gone(marker, monkeypatch):
    monkeypatch.setattr(core, "FEELING_NUDGE_MARKER", marker.parent / "no-such-dir" / marker.name)
    core._put_back_feeling_nudge(_good())
