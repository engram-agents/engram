"""#5081 step (b): the fallback log, a diagnostics side channel beside the model gate's
``fallback_newest_row`` notice, and the offline classifier that reads it.

When the gate's poll budget runs out without finding the calling row, the hook allows the write with the
``fallback_newest_row`` notice.  The transcript alone cannot say why the row was not found, because the
notice row is written after the budget ran out.  So, at the notice and only there, the hook appends one line
to ``$ENGRAM_HOME/logs/fallbacks-YYYYMMDD.jsonl`` holding the size the poll loop last saw.  Offline,
``classify_fallback`` puts each logged call in one of four classes: late, in_flight, out_of_window and
missed (plus ``absent`` when the row is not in the file at all).

Cells
  S  model_of_call fills an optional ``stats`` dict: polls and the poll loop's own last size
  L  the hook writes exactly one line at the notice, and no line on any other outcome
  F  a failed log write changes nothing and raises nothing
  P  14 days kept: the first write of a day deletes older day files, nothing else
  K  the classifier: one synthetic transcript per class, plus the window edge
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC_ENGRAM = REPO / "src" / "engram"
PRETOOL_FILE = SRC_ENGRAM / "hooks" / "claude" / "engram-model-gate-pretool.py"

import engram_signature as sig  # noqa: E402

SELF = "anthropic:opus"
AGENT_ID = "a0123456789abcdef"
# 2026-12-09 12:00:00 UTC: a fixed clock for the day-file and pruning cells.
NOW = 1796817600.0
DAY = "20261209"


# ------------------------------------------------------------------ helpers (same shapes as test_model_gate_4596)

def asst(model, text="hello"):
    return {"type": "assistant", "message": {"role": "assistant", "model": model,
                                              "content": [{"type": "text", "text": text}]}}


def call_row(model, tool_use_id, pad=0):
    blocks = [{"type": "text", "text": "x" * pad}, {"type": "tool_use", "id": tool_use_id,
                                                     "name": "mcp__engram__engram_add_observation", "input": {}}]
    return {"type": "assistant", "message": {"role": "assistant", "model": model, "content": blocks}}


def user(text="hi"):
    return {"type": "user", "message": {"role": "user", "content": text}}


def line(row) -> str:
    return json.dumps(row) + "\n"


def write_jsonl(path: Path, rows) -> Path:
    path.write_text("".join(line(r) for r in rows), encoding="utf-8")
    return path


def append_jsonl(path: Path, row) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line(row))
        fh.flush()


def set_lineage(h: Path, value):
    (h / "config.json").write_text(json.dumps({"self_lineage": value}), encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    set_lineage(h, SELF)
    return h


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def fast(isolate_hook_loads, monkeypatch):
    hook = _load(PRETOOL_FILE, "engram_model_gate_pretool_under_test_5081")
    monkeypatch.setattr(hook, "BUDGET_S", 0.12)
    monkeypatch.setattr(hook, "STEP_S", 0.01)
    monkeypatch.setattr(hook, "_now", lambda: NOW)
    return hook


def pay(tid="toolu_01", tpath=None, session="s1", **kw):
    p = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": "mcp__engram__engram_add_observation",
         "tool_use_id": tid, "tool_input": {}}
    if tpath is not None:
        p["transcript_path"] = str(tpath)
    p.update(kw)
    return p


def notice(res):
    """The notice code of an allow-with-context result, or the deny decision, or None for a silent allow."""
    if res is None:
        return None
    hso = res["hookSpecificOutput"]
    if hso.get("permissionDecision") == "deny":
        return "deny"
    return "fallback_newest_row" if "fallback_newest_row" in hso["additionalContext"] else "other-notice"


def log_file(home: Path, day=DAY) -> Path:
    return home / "logs" / f"fallbacks-{day}.jsonl"


def log_rows(home: Path, day=DAY):
    """(header, [data rows]) of one day file.  The header is found by its key, not its position (two sessions
    creating the day file at once can put a row before it); exactly one header per file."""
    rows = [json.loads(x) for x in log_file(home, day).read_text(encoding="utf-8").splitlines()]
    heads = [r for r in rows if "header" in r]
    assert len(heads) == 1, heads
    return heads[0], [r for r in rows if "header" not in r]


# ------------------------------------------------------------------ S: stats from model_of_call

def test_s1_fallback_fills_stats_with_polls_and_the_last_size_the_loop_saw(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    st = {}
    assert sig.model_of_call(t, "toolu_never", 0.1, 0.01, stats=st) == ("claude-opus-5-5", "fallback_newest_row", None)
    assert st["size_at_expiry"] == t.stat().st_size
    assert isinstance(st["polls"], int) and st["polls"] >= 2


def test_s2_the_size_is_the_last_poll_read_not_a_first_read(tmp_path, monkeypatch):
    """A row that is not the calling row lands after the first poll: the logged size is the size after it.
    Deterministic: the loop's first sleep appends the row (no timer race on a loaded runner).
    Mutation: record the size of the first read only -> smaller -> red."""
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    first = t.stat().st_size
    real_sleep, calls = time.sleep, []

    def sleep_then_append(s):
        if not calls:
            append_jsonl(t, user("later"))
        calls.append(s)
        real_sleep(s)
    monkeypatch.setattr(sig.time, "sleep", sleep_then_append)
    st = {}
    sig.model_of_call(t, "toolu_never", 0.1, 0.01, stats=st)
    assert calls, "the loop never slept"
    assert t.stat().st_size > first
    assert st["size_at_expiry"] == t.stat().st_size


def test_s3_a_zero_budget_still_polls_once(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    st = {}
    sig.model_of_call(t, "toolu_never", 0.0, 0.01, stats=st)
    assert st == {"polls": 1, "size_at_expiry": t.stat().st_size}


def test_s4_stats_is_optional_and_a_non_dict_is_ignored(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    assert sig.model_of_call(t, "toolu_never", 0.0, 0.01) == ("claude-opus-5-5", "fallback_newest_row", None)
    assert sig.model_of_call(t, "toolu_never", 0.0, 0.01, stats="no") == (
        "claude-opus-5-5", "fallback_newest_row", None)


def test_s5_no_poll_no_size(tmp_path):
    """No tool_use id: the loop never runs, so there is no size to report (the fallback answers alone)."""
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    st = {}
    sig.model_of_call(t, None, 0.1, 0.01, stats=st)
    assert st == {"polls": 0}


# ------------------------------------------------------------------ L: one line at the notice, none elsewhere

def test_l1_a_fallback_notice_writes_one_line_with_the_fields(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "sess-main.jsonl", [asst("claude-opus-5-5"), user()])
    assert notice(fast.decide(pay(tid="toolu_L1", tpath=t), home)) == "fallback_newest_row"
    header, rows = log_rows(home)
    assert "header" in header and "not the record" in header["header"]
    assert len(rows) == 1
    r = rows[0]
    assert set(r) == {"t", "id", "size_at_expiry", "budget_s", "polls", "transcript"}
    assert r["id"] == "toolu_L1"
    assert r["size_at_expiry"] == t.stat().st_size
    assert r["budget_s"] == 0.12
    assert r["polls"] >= 2
    assert r["transcript"] == "sess-main.jsonl"
    assert r["t"].startswith("2026-12-09T12:00:00")


def test_l2_a_second_notice_appends_without_a_second_header(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    fast.decide(pay(tid="toolu_a", tpath=t), home)
    fast.decide(pay(tid="toolu_b", tpath=t), home)
    header, rows = log_rows(home)
    assert [r["id"] for r in rows] == ["toolu_a", "toolu_b"]
    assert sum("header" in r for r in rows) == 0


def test_l3_a_found_calling_row_writes_nothing(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-opus-5-5", "toolu_01")])
    assert notice(fast.decide(pay(tpath=t), home)) is None
    assert not (home / "logs").exists()


def test_l4_a_fallback_lineage_mismatch_deny_writes_nothing(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5"), user()])
    assert notice(fast.decide(pay(tpath=t), home)) == "deny"
    assert not (home / "logs").exists()


@pytest.mark.parametrize("rows", [
    [user()],                                   # budget_expired_no_row
    [asst("mystery-opus-9"), user()],           # unmapped_model on the fallback
])
def test_l5_other_fallback_codes_write_nothing(fast, home, tmp_path, rows):
    t = write_jsonl(tmp_path / "t.jsonl", rows)
    assert notice(fast.decide(pay(tpath=t), home)) in ("other-notice", "deny")
    assert not (home / "logs").exists()


def test_l6_a_helper_agents_line_carries_its_session_id_and_own_basename(fast, home, tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-opus-5-5")])
    d = tmp_path / "sess-1" / "subagents"
    d.mkdir(parents=True)
    sub = write_jsonl(d / f"agent-{AGENT_ID}.jsonl", [asst("claude-opus-5-5"), user()])
    res = fast.decide(pay(tpath=parent, session="sess-1", agent_id=AGENT_ID, agent_type="engram-pr-reviewer"), home)
    assert notice(res) == "fallback_newest_row"
    _, rows = log_rows(home)
    assert len(rows) == 1
    assert rows[0]["session_id"] == "sess-1"
    assert rows[0]["transcript"] == f"agent-{AGENT_ID}.jsonl"
    assert rows[0]["size_at_expiry"] == sub.stat().st_size


# ------------------------------------------------------------------ F: a failed write changes nothing

def test_f1_logs_path_is_a_file_result_unchanged_nothing_raised(fast, home, tmp_path):
    (home / "logs").write_text("not a directory", encoding="utf-8")
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    assert notice(fast.decide(pay(tpath=t), home)) == "fallback_newest_row"
    assert (home / "logs").read_text(encoding="utf-8") == "not a directory"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_f2_read_only_logs_dir_result_unchanged(fast, home, tmp_path):
    logs = home / "logs"
    logs.mkdir()
    logs.chmod(0o500)
    try:
        t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
        assert notice(fast.decide(pay(tpath=t), home)) == "fallback_newest_row"
        assert list(logs.iterdir()) == []
    finally:
        logs.chmod(0o700)


def test_f3_the_log_writer_never_raises(fast, home, tmp_path, monkeypatch):
    """Whatever the writer meets (here: the clock itself fails), the decision is the same."""
    def boom():
        raise RuntimeError("clock")
    monkeypatch.setattr(fast, "_now", boom)
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    assert notice(fast.decide(pay(tpath=t), home)) == "fallback_newest_row"


# ------------------------------------------------------------------ P: 14 days kept

def test_p1_the_first_write_of_a_day_prunes_day_files_older_than_14_days(fast, home, tmp_path):
    logs = home / "logs"
    logs.mkdir()
    keep = ["fallbacks-20261126.jsonl",   # 13 days before 20261209: the 14th day kept
            "fallbacks-20261208.jsonl",
            "other-20250101.jsonl", "fallbacks-notes.txt"]
    drop = ["fallbacks-20261125.jsonl",   # 14 days before: gone
            "fallbacks-20250101.jsonl"]
    for n in keep + drop:
        (logs / n).write_text("{}\n", encoding="utf-8")
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    fast.decide(pay(tpath=t), home)
    names = sorted(p.name for p in logs.iterdir())
    assert names == sorted(keep + [f"fallbacks-{DAY}.jsonl"])


def test_p2_pruning_runs_only_when_the_day_file_is_created(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    fast.decide(pay(tid="toolu_a", tpath=t), home)
    old = home / "logs" / "fallbacks-20250101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    fast.decide(pay(tid="toolu_b", tpath=t), home)
    assert old.exists()


# ------------------------------------------------------------------ K: the offline classifier

def _layout(tmp_path, before_rows, calling, after_rows=()):
    """(path, start, end): the calling row's first byte and the byte after its newline."""
    head = "".join(line(r) for r in before_rows)
    body = line(calling)
    tail = "".join(line(r) for r in after_rows)
    p = tmp_path / "t.jsonl"
    p.write_text(head + body + tail, encoding="utf-8")
    start = len(head.encode())
    return p, start, start + len(body.encode())


def test_k1_late_row_starts_at_or_after_the_size(tmp_path):
    p, s, _ = _layout(tmp_path, [asst("claude-opus-5-5")], call_row("claude-opus-5-5", "toolu_K"))
    assert sig.classify_fallback(p, "toolu_K", s) == "late"
    assert sig.classify_fallback(p, "toolu_K", s + 1) == "in_flight"


def test_k2_in_flight_row_was_partial_at_expiry(tmp_path):
    p, s, e = _layout(tmp_path, [asst("claude-opus-5-5")], call_row("claude-opus-5-5", "toolu_K"))
    assert sig.classify_fallback(p, "toolu_K", e - 2) == "in_flight"
    # the JSON text ends one byte before the newline: complete without it
    assert sig.classify_fallback(p, "toolu_K", e - 1) == "missed"


def test_k3_out_of_window_edge_matches_the_scan(tmp_path):
    """The scan drops the line holding the window's first byte (r16), so a row starting exactly at
    size - window is out; one byte later it is in (r15)."""
    w = 1000
    p, s, e = _layout(tmp_path, [user("f")], call_row("claude-opus-5-5", "toolu_K"), [user("p" * 2000)])
    size = p.stat().st_size
    assert sig.classify_fallback(p, "toolu_K", size, window=size - s) == "out_of_window"
    assert sig.classify_fallback(p, "toolu_K", size, window=size - s + 1) == "missed"
    assert sig.classify_fallback(p, "toolu_K", size, window=w) == "out_of_window"


def test_k4_missed_row_complete_and_inside_the_window(tmp_path):
    p, s, e = _layout(tmp_path, [asst("claude-opus-5-5")], call_row("claude-opus-5-5", "toolu_K"), [user()])
    assert sig.classify_fallback(p, "toolu_K", p.stat().st_size) == "missed"


def test_k5_absent_and_unreadable(tmp_path):
    p, _, _ = _layout(tmp_path, [asst("claude-opus-5-5")], user())
    assert sig.classify_fallback(p, "toolu_K", p.stat().st_size) == "absent"
    assert sig.classify_fallback(tmp_path / "nope.jsonl", "toolu_K", 10) == "unreadable"


def test_k6_newest_matching_row_is_the_one_classified(tmp_path):
    """Two rows with one id (r17): the scan answers with the newest, so the classifier reads that one."""
    p, s, e = _layout(tmp_path, [call_row("claude-opus-5-5", "toolu_K"), user()], call_row("claude-opus-5-5", "toolu_K"))
    assert sig.classify_fallback(p, "toolu_K", s) == "late"


def test_k8_an_id_in_a_non_assistant_row_is_never_the_row_classified(tmp_path):
    """The tool_result row carries the same id after the calling row.  At expiry the calling row was complete
    and the result row not yet written: missed.  Mutation: drop the assistant check -> the result row (later,
    starting past the size) is classified -> late -> red."""
    p, s, e = _layout(tmp_path, [asst("claude-opus-5-5")], call_row("claude-opus-5-5", "toolu_K"),
                      [{"type": "user", "message": {"role": "user", "content": [
                          {"type": "tool_result", "tool_use_id": "toolu_K", "content": "done"}]}}])
    assert sig.classify_fallback(p, "toolu_K", e) == "missed"


def test_k7_default_window_is_the_scans_window():
    import inspect
    assert inspect.signature(sig.classify_fallback).parameters["window"].default == sig.CALL_WINDOW_BYTES
