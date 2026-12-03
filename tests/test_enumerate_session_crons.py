"""Tests for tools/enumerate_session_crons.py -- engram#4992 (tool half).

Cells C1..C11 (see the tool docstring for the decision table):

  C1  morning-wake is keep when alone, and still keep with
      --loop-kind morning-wake (row 1 beats row 2).
  C2  kind == --loop-kind -> cancel.
  C3  no loop-meta, body says "morning wake" and "loop-wake" -> keep, kind null.
  C4  malformed loop-meta (not JSON / kind not a string) -> kind null -> keep.
  C5  successful CronDelete -> gone; an error result does not delete.
  C6  expiry: 8 days old of 7 -> gone/expired; 6 days -> live; no timestamp
      -> "unknown", listed live, reason says unknown.
  C7  self-contamination: CronCreate JSON as TEXT in other tools' results
      yields no job.
  C8  CronCreate whose result has no job id -> no job.
  C9  schedule_wakeup_used true only for a ScheduleWakeup without stop.
  C10 missing transcript -> exit 2, stderr names the path, stdout empty.
  C11 real-shape fixture end to end.
Extra: one-shot result ("Scheduled one-shot task <id>") is recognised;
duplicate records for one tool_use id do not duplicate a job.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools.enumerate_session_crons import enumerate_session_crons  # noqa: E402

TOOL = os.path.join(PROJECT_ROOT, "tools", "enumerate_session_crons.py")
NOW = "2026-12-10T12:00:00Z"
MW_PROMPT = '<loop-wake>\n<loop-meta {"kind":"morning-wake"}>\nMORNING AUTO-WAKE go'
CREATE_OK = (
    "Scheduled recurring job {jid} (Every day at 8:02 AM). Next run: Dec 3 8:32am. "
    "Session-only (not written to disk, dies when Claude exits). "
    "Auto-expires after 7 days. Use CronDelete to cancel sooner."
)


def _use(tid, name, input_, ts="2026-12-09T12:00:00Z"):
    rec = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tid, "name": name, "input": input_}],
        },
    }
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def _res(tid, content):
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": content}],
        },
    }


def _create(tid, jid, prompt=MW_PROMPT, ts="2026-12-09T12:00:00Z", recurring=True,
            result=None):
    return [
        _use(tid, "CronCreate", {"cron": "2 8 * * *", "recurring": recurring, "prompt": prompt}, ts),
        _res(tid, CREATE_OK.format(jid=jid) if result is None else result),
    ]


def _delete(tid, jid, ok=True):
    return [
        _use(tid, "CronDelete", {"id": jid}),
        _res(tid, f"Cancelled job {jid}." if ok else f"Error: no such job {jid}."),
    ]


def _run(tmp_path, records, loop_kind=None, now=NOW):
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return enumerate_session_crons(p, loop_kind=loop_kind, now=now)


def _job(out, jid):
    return next(j for j in out["jobs"] if j["id"] == jid)


def test_c1_morning_wake_alone_keep_and_row1_beats_row2(tmp_path):
    recs = _create("a", "aaaaaaa1")
    out = _run(tmp_path, recs)
    assert _job(out, "aaaaaaa1")["action"] == "keep"
    assert _job(out, "aaaaaaa1")["kind"] == "morning-wake"
    out = _run(tmp_path, recs, loop_kind="morning-wake")
    assert _job(out, "aaaaaaa1")["action"] == "keep"
    assert "morning wake must survive sleep" in _job(out, "aaaaaaa1")["reason"]


def test_c2_matching_loop_kind_cancels(tmp_path):
    p = '<loop-wake>\n<loop-meta {"kind":"working"}>\nbody'
    out = _run(tmp_path, _create("a", "aaaaaaa1", p), loop_kind="working")
    assert _job(out, "aaaaaaa1")["action"] == "cancel"
    assert "this loop's pacer" in _job(out, "aaaaaaa1")["reason"]
    out = _run(tmp_path, _create("a", "aaaaaaa1", p))  # no --loop-kind
    assert _job(out, "aaaaaaa1")["action"] == "keep"


def test_c3_prompt_text_never_decides(tmp_path):
    p = "<loop-wake>\nthis is the morning wake loop-wake body, no meta line"
    out = _run(tmp_path, _create("a", "aaaaaaa1", p), loop_kind="working")
    j = _job(out, "aaaaaaa1")
    assert j["kind"] is None and j["action"] == "keep"
    assert out["morning_wake"] == {"live": [], "deleted": [], "expired": []}


def test_c4_malformed_loop_meta_is_null_kind(tmp_path):
    for p in [
        "<loop-wake>\n<loop-meta not json>\nx",
        '<loop-wake>\n<loop-meta {"kind": 5}>\nx',
        '<loop-wake>\n<loop-meta ["working"]>\nx',
        '<loop-wake>\n<loop-meta {"kind":"working"}\nx',  # no closing >
    ]:
        out = _run(tmp_path, _create("a", "aaaaaaa1", p), loop_kind="working")
        j = _job(out, "aaaaaaa1")
        assert j["kind"] is None, p
        assert j["action"] == "keep", p


def test_c4b_first_loop_meta_line_wins(tmp_path):
    p = '<loop-meta {"kind":"morning-wake"}>\n<loop-meta {"kind":"working"}>\n'
    out = _run(tmp_path, _create("a", "aaaaaaa1", p), loop_kind="working")
    assert _job(out, "aaaaaaa1")["kind"] == "morning-wake"
    assert _job(out, "aaaaaaa1")["action"] == "keep"


def test_c5_delete_success_vs_error(tmp_path):
    recs = _create("a", "aaaaaaa1") + _delete("d", "aaaaaaa1")
    out = _run(tmp_path, recs)
    assert _job(out, "aaaaaaa1")["deleted"] is True
    assert _job(out, "aaaaaaa1")["action"] == "gone"
    assert out["morning_wake"]["deleted"] == ["aaaaaaa1"]
    assert out["morning_wake"]["live"] == []
    recs = _create("a", "aaaaaaa1") + _delete("d", "aaaaaaa1", ok=False)
    out = _run(tmp_path, recs)
    assert _job(out, "aaaaaaa1")["deleted"] is False
    assert _job(out, "aaaaaaa1")["action"] == "keep"
    assert out["morning_wake"]["live"] == ["aaaaaaa1"]


def test_c5b_delete_result_for_other_id_does_not_count(tmp_path):
    recs = _create("a", "aaaaaaa1") + [
        _use("d", "CronDelete", {"id": "aaaaaaa1"}),
        _res("d", "Cancelled job bbbbbbb2."),
    ]
    assert _job(_run(tmp_path, recs), "aaaaaaa1")["deleted"] is False


def test_c6_expiry(tmp_path):
    old = _create("a", "aaaaaaa1", ts="2026-12-02T12:00:00Z")  # 8 days
    out = _run(tmp_path, old)
    assert _job(out, "aaaaaaa1")["expired"] is True
    assert _job(out, "aaaaaaa1")["action"] == "gone"
    assert out["morning_wake"]["expired"] == ["aaaaaaa1"]
    assert out["morning_wake"]["live"] == []

    young = _create("a", "aaaaaaa1", ts="2026-12-04T12:00:00Z")  # 6 days
    out = _run(tmp_path, young)
    assert _job(out, "aaaaaaa1")["expired"] is False
    assert out["morning_wake"]["live"] == ["aaaaaaa1"]

    edge = _create("a", "aaaaaaa1", ts="2026-12-03T12:00:00Z")  # exactly 7 days
    assert _job(_run(tmp_path, edge), "aaaaaaa1")["expired"] is True

    nots = _create("a", "aaaaaaa1", ts=None)
    out = _run(tmp_path, nots)
    j = _job(out, "aaaaaaa1")
    assert j["created_at"] is None and j["expired"] == "unknown"
    assert j["action"] == "keep"
    assert "unknown" in j["reason"]
    assert out["morning_wake"]["live"] == ["aaaaaaa1"]
    assert out["morning_wake"]["expired"] == []


def test_c6c_morning_wake_summary_counts_recurring_jobs_only(tmp_path):
    """A one-shot morning wake that already fired still reads as live, so it must not stand in for a deleted
    daily wake. Mutation: count one-shots in `morning_wake` -> red."""
    recs = (
        _create("r", "aaaaaaa1", ts="2026-12-08T10:00:00Z")
        + _delete("d", "aaaaaaa1")
        + _create("o", "bbbbbbb2", ts="2026-12-01T10:00:00Z", recurring=False,
                  result="Scheduled one-shot task bbbbbbb2 (15 8 7 11 *). Next run: Nov 7 8:15am.")
    )
    out = _run(tmp_path, recs)
    assert out["morning_wake"] == {"live": [], "deleted": ["aaaaaaa1"], "expired": []}
    assert _job(out, "bbbbbbb2")["kind"] == "morning-wake"  # the one-shot keeps its row


def test_c2b_empty_loop_kind_cancels_nothing(tmp_path):
    """A marker with no kind gives `--loop-kind ""`: that must not match anything. Mutation: pass the empty
    string through as a kind -> the kind-less "" cron below is cancelled -> red."""
    recs = _create("e", "aaaaaaa1", prompt='<loop-wake>\n<loop-meta {"kind":""}>\nx')
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    r = subprocess.run([sys.executable, "-B", TOOL, str(p), "--loop-kind", "", "--now", NOW],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert [j["action"] for j in json.loads(r.stdout)["jobs"]] == ["keep"]


def test_c2c_no_loop_kind_cancels_nothing_even_for_kindless_crons(tmp_path):
    """The skill's path when the marker has no kind: `--loop-kind` is left out, and every unidentified cron
    must stay, which is the failure #4992 records. One cron has no loop-meta line; the other carries the
    loop-meta text only inside prose. Mutation (peer read on #5005): drop the `loop_kind is not None` guard ->
    None == None -> both cancelled -> red."""
    recs = (_create("a", "aaaaaaa1", prompt="<loop-wake>\nheartbeat, no meta line")
            + _create("b", "bbbbbbb2", prompt='<loop-wake>\nsee <loop-meta {"kind":"heartbeat"}> in prose'))
    out = _run(tmp_path, recs)
    assert [(j["id"], j["kind"], j["action"]) for j in out["jobs"]] == [
        ("aaaaaaa1", None, "keep"), ("bbbbbbb2", None, "keep")]


def test_c2d_blank_loop_kind_through_the_function_cancels_nothing(tmp_path):
    """The empty-kind guard holds for a direct call too, not only at the CLI (round-2 review note).
    Mutation: drop the function-level normalisation -> the blank-kind cron is cancelled -> red."""
    recs = _create("e", "aaaaaaa1", prompt='<loop-wake>\n<loop-meta {"kind":" "}>\nx')
    out = _run(tmp_path, recs, loop_kind=" ")
    assert [j["action"] for j in out["jobs"]] == ["keep"]


def test_c6b_oneshot_never_expires(tmp_path):
    recs = _create(
        "a", "aaaaaaa1", ts="2026-01-01T00:00:00Z", recurring=False,
        result="Scheduled one-shot task aaaaaaa1 (15 8 7 11 *). Next run: Nov 7 8:15am.",
    )
    j = _job(_run(tmp_path, recs), "aaaaaaa1")
    assert j["recurring"] is False and j["expired"] is False and j["action"] == "keep"


def test_c7_self_contamination(tmp_path):
    create_json = json.dumps({"cron": "2 8 * * *", "recurring": True, "prompt": MW_PROMPT})
    text = f"CronCreate {create_json} -> {CREATE_OK.format(jid='cccccccc')}"
    recs = [
        _use("b", "Bash", {"command": "echo hi"}),
        _res("b", text),
        _use("e", "mcp__engram__engram_inspect", {"id": "ob_1"}),
        _res("e", [{"type": "text", "text": text}]),
    ]
    out = _run(tmp_path, recs)
    assert out["jobs"] == []
    assert out["morning_wake"] == {"live": [], "deleted": [], "expired": []}


def test_c7b_text_only_delete_does_not_count(tmp_path):
    recs = _create("a", "aaaaaaa1") + [
        _use("b", "Bash", {"command": "echo"}),
        _res("b", "Cancelled job aaaaaaa1."),
    ]
    assert _job(_run(tmp_path, recs), "aaaaaaa1")["deleted"] is False


def test_c8_no_job_id_no_job(tmp_path):
    recs = _create("a", "x", result="Error: cron expression invalid.")
    assert _run(tmp_path, recs)["jobs"] == []


def test_c9_schedule_wakeup_used(tmp_path):
    def sw(tid, **kw):
        return [_use(tid, "ScheduleWakeup", {"delaySeconds": 60, **kw}),
                _res(tid, "Next wakeup scheduled")]

    assert _run(tmp_path, sw("s"))["schedule_wakeup_used"] is True
    assert _run(tmp_path, sw("s", stop=True))["schedule_wakeup_used"] is False
    assert _run(tmp_path, sw("s", stop=True) + sw("t"))["schedule_wakeup_used"] is True
    assert _run(tmp_path, [])["schedule_wakeup_used"] is False
    assert _run(tmp_path, sw("s", stop=False))["schedule_wakeup_used"] is True


def test_c10_missing_transcript_exit_2(tmp_path):
    missing = tmp_path / "nope.jsonl"
    r = subprocess.run([sys.executable, "-B", TOOL, str(missing)],
                       capture_output=True, text=True)
    assert r.returncode == 2
    assert r.stdout == ""
    assert str(missing) in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1


def test_c11_real_shape(tmp_path):
    working = '<loop-wake>\n<loop-meta {"kind":"working"}>\nkeep going'
    recs = (
        _create("m1", "11111111", ts="2026-12-08T10:00:00Z")
        + _create("m2", "22222222", ts="2026-12-09T10:00:00Z")
        + _delete("d1", "11111111")
        + [_use("s1", "ScheduleWakeup", {"delaySeconds": 1200, "prompt": "x"}),
           _res("s1", "Next wakeup scheduled for 10:54:00 (in 1242s).")] * 3
        + _create("w", "33333333", working, ts="2026-12-09T11:00:00Z")
    )
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    r = subprocess.run(
        [sys.executable, "-B", TOOL, str(p), "--loop-kind", "working", "--now", NOW],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert [j["id"] for j in out["jobs"] if j["action"] == "cancel"] == ["33333333"]
    assert out["morning_wake"] == {"live": ["22222222"], "deleted": ["11111111"], "expired": []}
    assert out["schedule_wakeup_used"] is True
    assert _job(out, "11111111")["action"] == "gone"
    assert set(out["jobs"][0]) == {"id", "created_at", "recurring", "cron", "kind",
                                   "deleted", "expired", "action", "reason"}


def test_duplicate_records_do_not_duplicate_job(tmp_path):
    recs = _create("a", "aaaaaaa1", ts="2026-12-09T12:00:00Z") + _create("a", "aaaaaaa1", ts=None)
    out = _run(tmp_path, recs)
    assert len(out["jobs"]) == 1
    assert out["jobs"][0]["created_at"] == "2026-12-09T12:00:00Z"
    # untimestamped record first, timestamped duplicate later: timestamp is filled in
    recs = _create("a", "aaaaaaa1", ts=None) + _create("a", "aaaaaaa1", ts="2026-12-09T12:00:00Z")
    out = _run(tmp_path, recs)
    assert len(out["jobs"]) == 1
    assert out["jobs"][0]["created_at"] == "2026-12-09T12:00:00Z"
