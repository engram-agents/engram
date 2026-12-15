"""#5056 (part of #2652): `tools/perf/trace_from_telemetry.py` reads its call mix from `tool_timing.db`.

Since #2652 unit S-1 the server writes per-call timing to `<data-dir>/tool_timing.db` (user_version 1) and the
old `tool_timing` table inside knowledge.db is no longer written. The trace tool must read the NEW file only:

  1  a row in tool_timing.db is the row traced
  2  a row only in the OLD knowledge.db table is NOT traced (no fallback, not even when the new file is empty)
  3  absent tool_timing.db: exit 0, uniform fallback, the warning names tool_timing.db and says it is absent;
     the file is not created by the read
  4  user_version 2: no rows read, exit 0, the warning names the version
  5  agreement: the tool's open rule gives the same verdict as engram_stats._open_tool_timing_ro on
     usable / absent / user_version 2 / unreadable (no table, missing column, garbage bytes)
  6  present but unreadable (no table, garbage bytes, a table the open probe accepts but the query cannot read): no rows, exit 0, a warning that names the reason, no
     traceback; a FIFO, directory or dangling symlink at the path: exit 1 with the #3962 message, no trace file
  7  rows that exist but are all for tools dropped for lack of node ids: the warning says so

Cells 1, 2, 3, 4, 6 are red on the tool as it was before #5056 (it read knowledge.db's old table and said
"knowledge.db" in its warning). The cells that pin behaviour that must not change are noted on the cell.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

import engram_stats

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "perf" / "trace_from_telemetry.py"


def _load_tool():
    """Load the tool by file path under a distinct module name; no sys.path.insert(0, ...) (shadow guard)."""
    spec = importlib.util.spec_from_file_location("trace_from_telemetry_5056", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tool = _load_tool()

TT_DDL = """
CREATE TABLE tool_timing (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    tool_name   TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    status      TEXT NOT NULL,
    turn        INTEGER NOT NULL DEFAULT 0
)
"""


def _rows(tools):
    return [(f"2026-01-01T00:00:{i:02d}", t, 5, "ok", 0) for i, t in enumerate(tools)]


def _insert(conn, tools):
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,?)",
        _rows(tools))


def make_data_dir(base: Path, *, old_tools=(), new_tools=None, user_version=1, n_nodes=4) -> Path:
    """A data dir with a small knowledge.db (nodes + the OLD tool_timing table) and, unless new_tools is None,
    a tool_timing.db built with the real schema."""
    d = base / "data"
    d.mkdir()
    k = sqlite3.connect(d / "knowledge.db")
    k.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, claim TEXT)")
    k.executemany("INSERT INTO nodes VALUES (?,?,?)",
                  [(f"ob_{i}", "observation", "secret claim text") for i in range(n_nodes)])
    k.execute(TT_DDL)
    _insert(k, old_tools)
    k.commit()
    k.close()
    if new_tools is not None:
        t = sqlite3.connect(d / "tool_timing.db")
        t.execute(TT_DDL)
        _insert(t, new_tools)
        t.execute(f"PRAGMA user_version = {int(user_version)}")
        t.commit()
        t.close()
    return d


def run_main(d: Path, out: Path, capsys, n=8):
    """Drive the CLI main() in-process; returns (exit_status, stderr)."""
    status = 0
    try:
        tool.main(["--data-dir", str(d), "--out", str(out), "--n-calls", str(n), "--seed", "3"])
    except SystemExit as exc:
        status = exc.code if exc.code is not None else 0
    return status, capsys.readouterr().err


def traced_tools(out: Path):
    return [json.loads(ln)["tool_name"] for ln in out.read_text().splitlines()]


def timing_warning(err: str, d: Path) -> str:
    """The one no-rows warning line, with the data-dir path removed so a reason word cannot be matched by
    the test's own tmp directory name (it carries the test name)."""
    lines = [ln for ln in err.splitlines() if "tool_timing rows" in ln]
    assert len(lines) == 1, err
    return lines[0].replace(str(d), "<data-dir>")


# ---- 1 -------------------------------------------------------------------------------------------------

def test_1_a_row_in_tool_timing_db_is_the_row_traced(tmp_path, capsys):
    # one READ tool in a known order, plus a non-read tool that must be filtered out
    d = make_data_dir(tmp_path, new_tools=["engram_get_subgraph", "engram_add_observation",
                                            "engram_get_subgraph", "engram_get_subgraph"])
    out = tmp_path / "t" / "trace.jsonl"
    n = tool.generate_trace(d, out, n_calls=9, seed=3)
    assert n == 9
    assert traced_tools(out) == tool._expand_to_n(["engram_get_subgraph"] * 3, 9) == ["engram_get_subgraph"] * 9
    assert "tool_timing rows" not in capsys.readouterr().err  # rows found: no fallback warning


# ---- 2 -------------------------------------------------------------------------------------------------

def test_2a_old_table_row_is_not_traced_when_the_new_file_has_rows(tmp_path):
    d = make_data_dir(tmp_path, old_tools=["engram_inspect"] * 5, new_tools=["engram_surface"] * 2)
    out = tmp_path / "t" / "trace.jsonl"
    tool.generate_trace(d, out, n_calls=10, seed=3)
    assert traced_tools(out) == ["engram_surface"] * 10


def test_2b_old_table_rows_do_not_stand_in_when_the_new_file_is_empty(tmp_path, capsys):
    d = make_data_dir(tmp_path, old_tools=["engram_inspect"] * 5, new_tools=[])
    out = tmp_path / "t" / "trace.jsonl"
    tool.generate_trace(d, out, n_calls=40, seed=3)
    seq = traced_tools(out)
    assert len(seq) == 40 and set(seq) != {"engram_inspect"}, "the old table must not be the call mix"
    assert len(set(seq)) > 1, "uniform fallback expected"
    w = timing_warning(capsys.readouterr().err, d)
    assert "tool_timing.db" in w and "no matching rows" in w, w


# ---- 3 -------------------------------------------------------------------------------------------------

def test_3_absent_file_is_no_rows_exit_0_and_is_not_created(tmp_path, capsys):
    d = make_data_dir(tmp_path, old_tools=["engram_inspect"] * 5, new_tools=None)
    out = tmp_path / "t" / "trace.jsonl"
    status, err = run_main(d, out, capsys)
    assert status == 0, err
    assert "Traceback" not in err
    w = timing_warning(err, d)
    assert "tool_timing.db" in w and "absent" in w and "knowledge.db" not in w, w
    seq = traced_tools(out)
    assert len(seq) == 8 and seq != ["engram_inspect"] * 8, "no fallback to the old table"
    assert not (d / "tool_timing.db").exists(), "the read must never create the file"
    assert tool.generate_trace(d, tmp_path / "t2" / "trace.jsonl", n_calls=6, seed=3) == 6
    assert not (d / "tool_timing.db").exists()


# ---- 4 -------------------------------------------------------------------------------------------------

def test_4_user_version_2_reads_no_rows_and_names_the_version(tmp_path, capsys):
    d = make_data_dir(tmp_path, new_tools=["engram_surface"] * 5, user_version=2)
    out = tmp_path / "t" / "trace.jsonl"
    status, err = run_main(d, out, capsys, n=40)
    assert status == 0, err
    assert "Traceback" not in err
    w = timing_warning(err, d)
    assert "tool_timing.db" in w and "user_version 2" in w, w
    seq = traced_tools(out)
    assert len(seq) == 40 and set(seq) != {"engram_surface"}, "rows in a version-2 file must not be traced"


def _plant_no_table(d: Path):
    t = sqlite3.connect(d / "tool_timing.db")
    t.execute("PRAGMA user_version = 1")
    t.execute("CREATE TABLE unrelated (x INTEGER)")
    t.commit()
    t.close()


def _plant_missing_column(d: Path):
    t = sqlite3.connect(d / "tool_timing.db")
    t.execute("CREATE TABLE tool_timing (id INTEGER PRIMARY KEY, timestamp TEXT)")
    t.execute("PRAGMA user_version = 1")
    t.commit()
    t.close()


def _plant_no_id_column(d: Path):
    """Passes the open probe (it selects only timestamp and tool_name) and fails at the call-mix query's
    ORDER BY timestamp, id: the only shape that reaches the query-level handler in _load_call_mix."""
    t = sqlite3.connect(d / "tool_timing.db")
    t.execute("CREATE TABLE tool_timing (timestamp TEXT NOT NULL, tool_name TEXT NOT NULL)")
    t.execute("INSERT INTO tool_timing VALUES ('2026-01-01T00:00:00', 'engram_surface')")
    t.execute("PRAGMA user_version = 1")
    t.commit()
    t.close()


def _plant_garbage(d: Path):
    (d / "tool_timing.db").write_bytes(b"this is not a sqlite database " * 40)


# ---- 5 -------------------------------------------------------------------------------------------------

def _verdict_from_marker(conn, marker):
    if marker is None:
        conn.close()
        return "usable"
    return marker["file"]


@pytest.mark.parametrize("case,expected", [("v1", "usable"), ("absent", "absent"),
                                            ("v2", "unknown_user_version"),
                                            ("no_table", "unreadable"), ("missing_column", "unreadable"),
                                            ("garbage", "unreadable")])
def test_5_the_tool_and_engram_stats_agree_on_the_open_verdict(tmp_path, monkeypatch, case, expected):
    if case == "v1":
        d = make_data_dir(tmp_path, new_tools=["engram_surface"])
    elif case == "v2":
        d = make_data_dir(tmp_path, new_tools=["engram_surface"], user_version=2)
    else:
        d = make_data_dir(tmp_path, new_tools=None)
        if case == "no_table":
            _plant_no_table(d)
        elif case == "missing_column":
            _plant_missing_column(d)
        elif case == "garbage":
            _plant_garbage(d)
    monkeypatch.setattr(engram_stats.core, "DATA_DIR", d)
    stats_verdict = _verdict_from_marker(*engram_stats._open_tool_timing_ro())
    tool_verdict = _verdict_from_marker(*tool._open_tool_timing_ro(d))
    assert stats_verdict == expected, stats_verdict
    assert tool_verdict == stats_verdict


# ---- 6 -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("plant", [_plant_no_table, _plant_missing_column, _plant_garbage, _plant_no_id_column])
def test_6a_present_but_unreadable_is_no_rows_with_a_named_reason(tmp_path, capsys, plant):
    d = make_data_dir(tmp_path, old_tools=["engram_inspect"] * 5, new_tools=None)
    plant(d)
    out = tmp_path / "t" / "trace.jsonl"
    status, err = run_main(d, out, capsys)
    assert status == 0, err
    assert "Traceback" not in err
    w = timing_warning(err, d)
    assert "tool_timing.db" in w and "unreadable" in w, w
    assert len(traced_tools(out)) == 8 and traced_tools(out) != ["engram_inspect"] * 8


@pytest.mark.parametrize("kind", ["fifo", "dir", "dangling"])
def test_6b_a_fifo_or_directory_at_the_path_is_refused_not_absent(tmp_path, capsys, kind):
    d = make_data_dir(tmp_path, new_tools=None)
    slot = d / "tool_timing.db"
    if kind == "fifo":
        os.mkfifo(slot)
    elif kind == "dir":
        slot.mkdir()
    else:
        slot.symlink_to(d / "nowhere")  # engram_stats calls this absent; the tool refuses it (#3962)
    out = tmp_path / "t" / "trace.jsonl"
    status, err = run_main(d, out, capsys)
    assert status == 1, err
    assert err.startswith("[trace_from_telemetry] ") and str(slot) in err, err
    if kind != "dangling":
        assert ("is a FIFO" if kind == "fifo" else "is a directory") in err, err
    assert "Traceback" not in err
    assert not out.exists() and not out.parent.exists(), "a refusal must write no trace file"


# ---- 7 -------------------------------------------------------------------------------------------------

def test_7_rows_that_are_all_filtered_out_by_the_node_id_drop_are_not_reported_as_no_rows(tmp_path, capsys):
    """tool_timing.db HAS rows (engram_inspect, a node-id tool) but the graph has no nodes, so the tool drops
    them: the fallback warning must say that, not 'no matching rows'."""
    d = make_data_dir(tmp_path, new_tools=["engram_inspect"] * 3, n_nodes=0)
    out = tmp_path / "t" / "trace.jsonl"
    status, err = run_main(d, out, capsys)
    assert status == 0, err
    assert "Traceback" not in err
    w = timing_warning(err, d)
    assert "tool_timing.db" in w and "dropped for lack of node ids" in w and "no matching rows" not in w, w
    assert len(traced_tools(out)) == 8
