"""The recorded calls against the code (part of #5473, PR A). See `observation_recorder_5473.py`.

`test_replay_equals_recording[case]` replays each case in a fresh store and compares every surface with the recording
made on the code before the cut. `test_write_recordings` rewrites the data file; it runs only with
`ENGRAM_WRITE_RECORDINGS=1` and refuses once `_observation_write` exists, so a recording can only be made on the old body.
"""
import os
import sys

from pathlib import Path

import pytest

import observation_recorder_5473 as rec
from observation_cases_5473 import CASES

RECORDINGS = rec.load_recordings() if rec.DATA_FILE.exists() else {}
# What the cut changes ON PURPOSE (R5, R7, R8): case -> {surface: expected value written by hand}. Empty before the cut.
CHANGED_ON_PURPOSE: dict = {}


def expected_for(name: str) -> dict:
    return {**RECORDINGS[name], **CHANGED_ON_PURPOSE.get(name, {})}


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_replay_equals_recording(case, tmp_path, monkeypatch):
    assert case.name in RECORDINGS, "no recording for this case: record it on the code before the cut"
    got = rec.replay(case, tmp_path, monkeypatch)
    want = expected_for(case.name)
    differing = rec.differing_surfaces(want, got)
    assert not differing, {s: (want.get(s), got.get(s)) for s in differing}


def test_every_recording_has_a_case():
    assert sorted(RECORDINGS) == sorted(c.name for c in CASES)


@pytest.mark.skipif(not os.environ.get("ENGRAM_WRITE_RECORDINGS"), reason="writes the recordings; old body only")
def test_write_recordings(tmp_path_factory):
    records = {}
    for case in CASES:
        two = []
        for attempt in (1, 2):  # twice: a case that does not replay to the same record is not a recording
            with pytest.MonkeyPatch.context() as mp:
                two.append(rec.replay(case, tmp_path_factory.mktemp(f"{case.name[:30]}{attempt}"), mp))
                assert not hasattr(sys.modules["engram_observation"], "_observation_write"), (
                    "recordings are made on the body before the cut")
        assert two[0] == two[1], (case.name, rec.differing_surfaces(*two))
        records[case.name] = two[0]
    out = Path(os.environ["ENGRAM_WRITE_RECORDINGS"])  # a path outside the repository: the suite must not write into it
    rec.write_recordings(out, records)
