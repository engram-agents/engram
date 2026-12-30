"""The recorded calls against the code (part of #5473, PR A). See `observation_recorder_5473.py`.

`test_replay_equals_recording[case]` replays each case in a fresh store and compares every surface with the recording
in `tests/data/`, made on the body before the cut; `CHANGED_ON_PURPOSE` holds the hand-written values of the cases a named
change touches. How a later change re-records: write only for a change that is wanted, never to make a red cell green.
`ENGRAM_WRITE_RECORDINGS=<a path outside the repository>` makes `test_write_recordings` write the file (it replays each
case twice and refuses a case that does not replay to the same record); copy the file into `tests/data/` and name in the PR
which cases and which surfaces changed, and why.
"""
import os

from pathlib import Path

import pytest

import observation_recorder_5473 as rec
from observation_cases_5473 import CASES

RECORDINGS = rec.load_recordings() if rec.DATA_FILE.exists() else {}
EVENT_EMBED = ["embed", rec.EVENT]
_EXISTS = ["the prediction already exists, so its vector is not needed; it is still made, before the write (R7)"]


def _with_event_embeds(name: str, *positions: int) -> list:
    """The recorded `calls` with one embed of the prediction's text inserted at each position (counted in the NEW list)."""
    calls = list(RECORDINGS[name]["calls"])
    for at in positions:
        calls.insert(at, EVENT_EMBED)
    return calls


_MODEL_SWITCHED = {
    "reply": {"error": "nothing was written: the vector was made by another embedding model or dimension than this "
                       "store's"},
    "nodes": {}, "edges": {}, "edit_history": {}, "sequences": {}, "anchoring_log": [], "events": [],
}

# What the cut changes ON PURPOSE (R5, R7, R8): case -> {surface: expected value written by hand}, and the reason.
CHANGED_ON_PURPOSE: dict = {
    # R5: the stderr line about a replaced non-object blob is the answer's, so a call refused for changed metadata
    # (nothing replaced) no longer prints it.
    "changed_list_stored": {"stderr": ""},
    # R7: the prediction's vector is made before the write, for every predictive call with an event: one more embed of
    # the event's text, also when the prediction exists or the call is refused afterwards.
    "pred_event_exists": {"calls": _with_event_embeds("pred_event_exists", 8)},
    "vec_prediction_failed_event_exists": {"calls": _with_event_embeds("vec_prediction_failed_event_exists", 8, 9)},
    "vec_evidence_text_changed": {"calls": _with_event_embeds("vec_evidence_text_changed", 8)},
    "vec_observation_text_changed": {"calls": _with_event_embeds("vec_observation_text_changed", 8)},
    "vec_model_changed_new_url": {"calls": _with_event_embeds("vec_model_changed_new_url", 8)},
    "vec_model_changed_found_url": {"calls": _with_event_embeds("vec_model_changed_found_url", 6)},
    "vec_model_changed_event_exists_at_claim": {"calls": _with_event_embeds("vec_model_changed_event_exists_at_claim", 6)},
    "batch_two_items_one_new_event": {"calls": _with_event_embeds("batch_two_items_one_new_event", 20)},
    # R7: the model changes while the prediction's vector is made, which now happens before the write: the
    # observation's vector (made just before it) is of the old model, and the store step refuses by name. Before, the
    # prediction's vector was made after the switch, under the lock, and the call succeeded.
    "vec_model_changed_event_new": {
        **_MODEL_SWITCHED, "calls": RECORDINGS["vec_model_changed_event_new"]["calls"][:7]},
    "vec_model_changed_event_exists": {
        **_MODEL_SWITCHED, "calls": RECORDINGS["vec_model_changed_event_exists"]["calls"][:6] + [EVENT_EMBED]},
    # R8: the changed-metadata refusal comes from the write, before the reply is built: the polarity check (which
    # raised in the recording) is not reached, and neither is the thresholds read.
    "reply_polarity_raises_and_metadata_changed": {
        "reply": {"error": "Evidence node 'ev_0001' changed while this call was running (another write got there "
                           "first). Nothing was changed. Re-read the node and retry.",
                  "refusal": "changed_concurrently"},
        "calls": RECORDINGS["reply_polarity_raises_and_metadata_changed"]["calls"][:-1]},
}


def expected_for(name: str) -> dict:
    return {**RECORDINGS[name], **CHANGED_ON_PURPOSE.get(name, {})}


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_replay_equals_recording(case, tmp_path, monkeypatch):
    assert case.name in RECORDINGS, "no recording for this case: record it on the code before the cut"
    got = rec.replay(case, tmp_path, monkeypatch)
    want = expected_for(case.name)
    differing = rec.differing_surfaces(want, got)
    assert not differing, {s: (want.get(s), got.get(s)) for s in differing}


def test_each_change_on_purpose_is_a_real_difference_from_the_recording():
    """Green because every entry of CHANGED_ON_PURPOSE names a surface whose hand-written value differs from the
    recording (an entry that equals the recording would hide that the change is gone)."""
    for name, surfaces in CHANGED_ON_PURPOSE.items():
        assert name in RECORDINGS
        for surface, value in surfaces.items():
            assert value != RECORDINGS[name][surface], (name, surface)


def test_every_recording_has_a_case():
    assert sorted(RECORDINGS) == sorted(c.name for c in CASES)


@pytest.mark.skipif(not os.environ.get("ENGRAM_WRITE_RECORDINGS"), reason="writes the recordings; only on request")
def test_write_recordings(tmp_path_factory):
    records = {}
    for case in CASES:
        two = []
        for attempt in (1, 2):  # twice: a case that does not replay to the same record is not a recording
            with pytest.MonkeyPatch.context() as mp:
                two.append(rec.replay(case, tmp_path_factory.mktemp(f"{case.name[:30]}{attempt}"), mp))
        assert two[0] == two[1], (case.name, rec.differing_surfaces(*two))
        records[case.name] = two[0]
    out = Path(os.environ["ENGRAM_WRITE_RECORDINGS"])  # a path outside the repository: the suite must not write into it
    rec.write_recordings(out, records)
