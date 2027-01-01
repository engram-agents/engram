"""Cells for engram#5319 (ask 2): tools/model_ids_seen.py, the seat-side list of model ids and which are unmapped.

Every cell builds a tmp tree and points ``--claude-root`` / ``--codex-root`` at it; ``HOME`` and ``CODEX_HOME``
are patched so a real seat's files are never read.  The self lineage and the model table are patched where a
cell needs them.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import engram_core as core  # noqa: E402
import engram_trust  # noqa: E402

_TOOL = Path(__file__).resolve().parent.parent / "tools" / "model_ids_seen.py"
_spec = importlib.util.spec_from_file_location("model_ids_seen_under_test", _TOOL)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

CLAUDE_ID = "claude-opus-4-7"
GPT = "gpt-6.3-astra"
UNMAPPED_NEIGHBOUR = "gpt-6.3-astra-preview"
REMARK = "a row needs an issue number before this line is valid"


def today():
    return datetime.now(timezone.utc).date()


def ts(days_ago=0):
    d = today() - timedelta(days=days_ago)
    return f"{d.isoformat()}T12:00:00.000Z"


def day(days_ago):
    return (today() - timedelta(days=days_ago)).isoformat()


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n")
    return path


def asst(model, days_ago=0):
    return {"type": "assistant", "timestamp": ts(days_ago), "message": {"role": "assistant", "model": model}}


def att(model, days_ago=0):
    return {"type": "attachment", "timestamp": ts(days_ago),
            "attachment": {"type": "model", "identity": {"modelId": model}}}


def turn(model, days_ago=0):
    return {"type": "turn_context", "timestamp": ts(days_ago), "payload": {"model": model}}


def usage(model, days_ago=0):
    return {"type": "token_usage_record", "timestamp": ts(days_ago), "payload": {"model": model}}


@pytest.fixture
def seat(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex-home"))
    monkeypatch.setattr(core, "_self_lineage", lambda: "anthropic:opus")
    root = tmp_path / "ZZsecretdirZZ"
    return {"claude": root / "claude", "codex": root / "codex", "root": root}


def run(seat, capsys, *extra, json_out=False):
    argv = ["--claude-root", str(seat["claude"]), "--codex-root", str(seat["codex"]), *extra]
    if json_out:
        argv.append("--json")
    code = tool.main(argv)
    return code, capsys.readouterr().out


def claude_file(seat, rows, proj="ZZprojdirZZ", name="11111111-2222-3333-4444-ZZsessionZZ"):
    return write(seat["claude"] / proj / f"{name}.jsonl", rows)


def codex_file(seat, rows):
    return write(seat["codex"] / "2026" / "01" / "01" / "rollout-ZZrolloutZZ.jsonl", rows)


def test_1_claude_only_mapped(seat, capsys):
    claude_file(seat, [asst(CLAUDE_ID)])
    code, out = run(seat, capsys)
    assert code == 0
    assert "claude: 1 files" in out
    assert "claude-subagents: 0 files" in out
    assert "codex: 0 files (root absent)" in out
    assert f"{CLAUDE_ID}  message.model  anthropic:opus  1 rows" in out
    assert "UNMAPPED" not in out


def test_2_unmapped_codex_fixture_line(seat, capsys, monkeypatch):
    monkeypatch.delitem(engram_trust._NON_CLAUDE_MODEL_TABLE, GPT)
    codex_file(seat, [turn(GPT, 3), turn(GPT, 1)])
    code, out = run(seat, capsys)
    assert code == 3
    assert "UNMAPPED" in out
    assert f"{GPT}\tturn_context.payload.model, read {day(3)}" in out
    assert f"read {day(0)}" not in out
    assert REMARK in out


def test_3_real_table_maps_the_astra_id(seat, capsys):
    codex_file(seat, [turn(GPT, 2)])
    code, out = run(seat, capsys)
    assert code == 0
    assert "openai:gpt" in out and "UNMAPPED" not in out


def test_4_one_row_per_field(seat, capsys):
    claude_file(seat, [asst(CLAUDE_ID, 5), asst(CLAUDE_ID, 2), att(CLAUDE_ID, 4)])
    code, out = run(seat, capsys, json_out=True)
    rep = json.loads(out)
    rows = {r["field"]: r for r in rep["ids"]}
    assert set(rows) == {"message.model", "attachment.identity.modelId"}
    assert rows["message.model"]["rows"] == 2
    assert (rows["message.model"]["first"], rows["message.model"]["last"]) == (day(5), day(2))
    assert rows["attachment.identity.modelId"]["rows"] == 1
    assert rows["attachment.identity.modelId"]["first"] == day(4)


def test_5_own_foreign_dash(seat, capsys, monkeypatch):
    claude_file(seat, [asst(CLAUDE_ID), att("claude-sonnet-4-5")])
    codex_file(seat, [turn(GPT)])
    _, out = run(seat, capsys, json_out=True)
    rel = {(r["id"], r["field"]): r["relation"] for r in json.loads(out)["ids"]}
    assert rel[(CLAUDE_ID, "message.model")] == "own"
    assert rel[(GPT, "turn_context.payload.model")] == "foreign"
    assert core.model_id_to_lineage("claude-sonnet-4-5") == "anthropic:sonnet"
    assert rel[("claude-sonnet-4-5", "attachment.identity.modelId")] == "foreign"
    monkeypatch.setattr(core, "_self_lineage", lambda: "")
    _, out = run(seat, capsys, json_out=True)
    assert {r["relation"] for r in json.loads(out)["ids"]} == {"-"}


def test_6_window(seat, capsys):
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR, 40), asst(CLAUDE_ID, 1)])
    code, out = run(seat, capsys)
    assert code == 0
    assert "older than window: 1 distinct ids (use --since)" in out
    assert UNMAPPED_NEIGHBOUR not in out
    code, out = run(seat, capsys, "--since", day(60))
    assert code == 3
    assert "older than window: 0 distinct ids" in out
    assert UNMAPPED_NEIGHBOUR in out


def test_7_token_usage_is_advisory_only(seat, capsys):
    codex_file(seat, [turn(GPT), usage(UNMAPPED_NEIGHBOUR)])
    code, out = run(seat, capsys, json_out=True)
    rep = json.loads(out)
    assert code == 0
    assert rep["advisory_token_usage_only"] == [UNMAPPED_NEIGHBOUR]
    assert all(r["id"] != UNMAPPED_NEIGHBOUR for r in rep["ids"])
    assert rep["advisory_disagreements"] == [[GPT, UNMAPPED_NEIGHBOUR]]
    code, text = run(seat, capsys)
    assert code == 0
    assert f"seen only in token_usage_record (the gate does not read this field): {UNMAPPED_NEIGHBOUR}" in text
    assert "UNMAPPED" not in text


@pytest.mark.parametrize("json_out", [False, True])
def test_8_no_paths_in_output(seat, capsys, json_out):
    claude_file(seat, [asst(CLAUDE_ID), "not json"])
    write(seat["claude"] / "ZZprojdirZZ" / "11111111-2222-3333-4444-ZZsessionZZ" / "subagents" / "agent-ZZagentZZ.jsonl",
          [asst(CLAUDE_ID)])
    codex_file(seat, [turn(GPT), usage("gpt-x")])
    code, out = run(seat, capsys, json_out=json_out)
    if json_out:
        assert json.loads(out)["files_per_role"] == {"claude": 1, "claude-subagents": 1, "codex": 1}
    else:
        assert "claude-subagents: 1 files" in out
    for token in ("ZZsecretdirZZ", "ZZprojdirZZ", "ZZsessionZZ", "ZZagentZZ", "ZZrolloutZZ", "11111111-2222",
                  str(seat["root"]), os.uname().nodename, "rollout-", ".jsonl"):
        assert token not in out, token


def test_9_malformed_lines_counted_not_fatal(seat, capsys):
    claude_file(seat, ["{bad json", "[1, 2]", {"type": "user", "message": "text"}, "", asst(CLAUDE_ID)])
    code, out = run(seat, capsys)
    assert code == 0
    assert "malformed lines skipped: 2" in out  # a string `message` is valid JSON the gate skips: not counted


def test_9b_codex_non_dict_payload_is_malformed(seat, capsys):
    codex_file(seat, [{"type": "turn_context", "timestamp": ts(), "payload": "x"},
                      {"type": "token_usage_record", "timestamp": ts(), "payload": [1]}, turn(GPT)])
    code, out = run(seat, capsys)
    assert code == 0
    assert "malformed lines skipped: 2" in out


def test_9c_present_empty_root_says_plain_zero(seat, capsys):
    seat["codex"].mkdir(parents=True)
    claude_file(seat, [asst(CLAUDE_ID)])
    _, out = run(seat, capsys)
    assert "codex: 0 files;" in out or out.splitlines()[1].endswith("codex: 0 files")
    assert "(root absent)" not in out
    rep = json.loads(run(seat, capsys, json_out=True)[1])
    assert rep["absent_roots"] == []


def test_9d_absent_roots_in_json(seat, capsys):
    rep = json.loads(run(seat, capsys, json_out=True)[1])
    assert rep["absent_roots"] == ["claude", "claude-subagents", "codex"]


def test_10_json_round_trips_with_listed_keys(seat, capsys, monkeypatch):
    monkeypatch.delitem(engram_trust._NON_CLAUDE_MODEL_TABLE, GPT)
    codex_file(seat, [turn(GPT)])
    code, out = run(seat, capsys, json_out=True)
    assert code == 3
    rep = json.loads(out)
    assert {"window", "files_per_role", "fields_read", "ids", "fixture_lines", "older_than_window_distinct",
            "malformed_lines", "advisory_token_usage_only"} <= set(rep)
    assert rep["files_per_role"] == {"claude": 0, "claude-subagents": 0, "codex": 1}
    assert rep["ids"][0]["lineage"] == "UNMAPPED"
    assert rep["fixture_lines"] == [f"{GPT}\tturn_context.payload.model, read {day(0)}"]


def test_11_suffix_strip_equals_the_gate_rule():
    cases = {"claude-opus-4-7[1m]": "claude-opus-4-7", "claude-opus-4-7[200k] ": "claude-opus-4-7",
             "claude-opus-4-7": "claude-opus-4-7", "claude-opus[x]y": "claude-opus[x]y"}
    for raw, want in cases.items():
        assert tool.strip_suffix(raw) == want
        assert core.model_id_to_lineage(raw) == core.model_id_to_lineage(tool.strip_suffix(raw))
    assert core.model_id_to_lineage("claude-opus[x]y") == ""  # the mid-string bracket is NOT stripped by the gate


def test_11b_raw_shown_beside_stripped(seat, capsys):
    claude_file(seat, [asst(CLAUDE_ID + "[1m]"), asst(CLAUDE_ID)])
    _, out = run(seat, capsys)
    assert f"{CLAUDE_ID} (raw: {CLAUDE_ID}[1m])  message.model  anthropic:opus  2 rows" in out


def test_11c_synthetic_and_blank_are_skipped(seat, capsys):
    claude_file(seat, [asst("<synthetic>"), asst("  "), asst(CLAUDE_ID)])
    _, out = run(seat, capsys, json_out=True)
    assert [r["id"] for r in json.loads(out)["ids"]] == [CLAUDE_ID]


def test_11d_mtime_fallback_and_bad_date(seat, capsys):
    p = claude_file(seat, [{"type": "assistant", "message": {"model": CLAUDE_ID}}])
    old = (datetime.now(timezone.utc) - timedelta(days=4)).timestamp()
    os.utime(p, (old, old))
    _, out = run(seat, capsys, json_out=True)
    rep = json.loads(out)
    assert rep["ids"][0]["first"] == day(4)
    assert rep["window"]["rows_dated_by_mtime"] == 1
    with pytest.raises(SystemExit) as e:
        tool.main(["--since", "not-a-date"])
    assert e.value.code == 2


def test_12_read_only(seat, capsys):
    claude_file(seat, [asst(CLAUDE_ID)])
    codex_file(seat, [turn(GPT)])

    def snap():
        out = {}
        for base, dirs, files in os.walk(seat["root"].parent):
            for n in dirs + files:
                p = os.path.join(base, n)
                st = os.stat(p)
                out[p] = (st.st_mtime_ns, st.st_size)
        return out

    before = snap()
    run(seat, capsys)
    run(seat, capsys, json_out=True)
    assert snap() == before


def test_13_exact_lookup_not_a_prefix_guess(seat, capsys, monkeypatch):
    """The neighbour id is unmapped under the real table; a startswith family guess would map it."""
    codex_file(seat, [turn(UNMAPPED_NEIGHBOUR)])
    code, out = run(seat, capsys)
    assert code == 3 and "UNMAPPED" in out


HOSTILE = ["/home/someone/hostzz.example.org/model", "model with space", "vendor/model-x"]
ADV_ONLY = "adv/only host.zz"
FORBIDDEN = ("adv/", "host.zz", "hostzz", "example.org", "/home", "with space", "vendor/", "model-x", "/model")


def _sha(text):
    import hashlib
    return "<withheld id sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12] + ">"


@pytest.mark.parametrize("json_out", [False, True])
def test_14_non_model_shaped_ids_are_withheld(seat, capsys, json_out):
    claude_file(seat, [asst(h) for h in HOSTILE] + [att(HOSTILE[0]), asst(CLAUDE_ID)])
    codex_file(seat, [turn(HOSTILE[2]), usage(ADV_ONLY)])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 3  # unmapped, withheld ids still count
    for bad in FORBIDDEN:
        assert bad not in out, bad
    for h in HOSTILE:
        assert _sha(h) in out
    assert f"{CLAUDE_ID}  message.model  anthropic:opus  1 rows" in out if not json_out else CLAUDE_ID in out
    if json_out:
        rep = json.loads(out)
        flags = {r["id"]: r["withheld"] for r in rep["ids"]}
        assert flags[CLAUDE_ID] is False
        assert all(flags[_sha(h)] is True for h in HOSTILE)
        assert all(r["raw"] == [] for r in rep["ids"] if r["withheld"])
        assert all("\t" not in line or _sha(HOSTILE[0]) not in line for line in rep["fixture_lines"])
        assert not any(_sha(h) in " ".join(rep["fixture_lines"]) for h in HOSTILE)
        assert rep["advisory_token_usage_only"] == [_sha(ADV_ONLY)]
    else:
        assert f"{_sha(HOSTILE[0])}: {tool.WITHHELD_NOTE}" in out
        assert f"{_sha(HOSTILE[0])}\t" not in out
        assert f"seen only in token_usage_record (the gate does not read this field): {_sha(ADV_ONLY)}" in out


@pytest.mark.parametrize("json_out", [False, True])
def test_14b_withheld_suffix_raw_and_disagreement(seat, capsys, json_out):
    codex_file(seat, [turn(GPT), usage("/home/someone/hostzz.example.org/m")])
    claude_file(seat, [asst(CLAUDE_ID + "[/home/someone/hostzz.example.org]")])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 0
    for bad in FORBIDDEN:
        assert bad not in out, bad
    assert _sha("/home/someone/hostzz.example.org/m") in out


def test_14c_withheld_id_mapped_by_table_is_not_unmapped(seat, capsys, monkeypatch):
    """The lookup runs on the real string, not the placeholder."""
    odd = "vendor/odd-model"
    monkeypatch.setitem(engram_trust._NON_CLAUDE_MODEL_TABLE, odd, ("openai", "gpt", "1.0"))
    claude_file(seat, [asst(odd)])
    code, out = run(seat, capsys)
    assert code == 0 and "vendor/" not in out and _sha(odd) in out and "openai:gpt" in out


def test_15_fixture_date_is_earliest_sighting_overall(seat, capsys):
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR, 40), asst(UNMAPPED_NEIGHBOUR, 5)])
    code, out = run(seat, capsys, json_out=True)
    rep = json.loads(out)
    assert code == 3
    assert rep["ids"][0]["first"] == day(5) and rep["ids"][0]["rows"] == 1
    assert rep["fixture_lines"] == [f"{UNMAPPED_NEIGHBOUR}\tmessage.model, read {day(40)}"]
    assert rep["older_than_window_distinct"] == 0


RAW_WS = ["\n", "\r", "\t", "\u2028", "\u00a0"]


@pytest.mark.parametrize("json_out", [False, True])
def test_16_whitespace_before_bracket_never_reaches_output(seat, capsys, json_out):
    ids = {ws: f"zzws-{i}" for i, ws in enumerate(RAW_WS)}
    claude_file(seat, [asst(f"{mid}{ws}[1m]") for ws, mid in ids.items()] + [asst(CLAUDE_ID + " [1m]")])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 3
    if json_out:
        rep = json.loads(out)
        raws = {r["id"]: r["raw"] for r in rep["ids"]}
        for mid in ids.values():
            assert mid in raws and raws[mid] == []
        assert raws[CLAUDE_ID] == [CLAUDE_ID + " [1m]"]
    else:
        rows = [ln for ln in out.splitlines() if "  message.model  " in ln]
        assert len(rows) == len(RAW_WS) + 1  # no split row
        assert len(out.rstrip("\n").splitlines()) == len(out.rstrip("\n").split("\n"))
        for mid in ids.values():
            assert any(ln.startswith(f"{mid}  message.model") for ln in rows)
        assert f"{CLAUDE_ID} (raw: {CLAUDE_ID} [1m])  message.model" in out
        assert out.count("(raw:") == 1
    # "\n" is the line separator and "\t" the fixture-line separator; neither may come from a raw id.
    for ws in ("\r", "\u2028", "\u00a0"):
        assert ws not in out
    body = [ln for ln in out.split("\n") if not ln.startswith("zzws-") or "  message.model  " in ln]
    assert all("\t" not in ln for ln in body)


def test_17_documented_dotted_non_model_string_prints_as_unmapped(seat, capsys):
    """The documented bound: a dotted string of model-id shape is not detected as a host name; it prints, UNMAPPED."""
    dotted = "host.internal.example.com"
    claude_file(seat, [asst(dotted)])
    code, out = run(seat, capsys)
    assert code == 3
    assert f"{dotted}  message.model  UNMAPPED" in out
    assert "withheld" not in out
    assert "read the output before pasting it" in " ".join(tool.__doc__.split())
    with pytest.raises(SystemExit):
        tool.main(["--help"])
    assert "read the output before pasting it" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("json_out", [False, True])
def test_18_long_bracket_raw_is_not_printed(seat, capsys, json_out):
    """A raw id whose bracket is longer than the bound is omitted; the stripped id still prints and still maps."""
    claude_file(seat, [asst(CLAUDE_ID + "[" + "a" * 5000 + "]")])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 0  # the stripped id maps
    assert "a" * 5000 not in out
    assert len(out) < 4000
    assert CLAUDE_ID in out
    if json_out:
        rep = json.loads(out)
        assert [r["raw"] for r in rep["ids"]] == [[]]
    else:
        assert "(raw:" not in out


@pytest.mark.parametrize("json_out", [False, True])
def test_18b_long_bracket_unmapped_still_exits_3(seat, capsys, json_out):
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR + "[" + "a" * 5000 + "]")])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 3
    assert "a" * 5000 not in out
    assert len(out) < 4000
    assert UNMAPPED_NEIGHBOUR in out


@pytest.mark.parametrize("json_out", [False, True])
def test_18c_bracket_bound_is_exactly_40(seat, capsys, json_out):
    ok = CLAUDE_ID + "[" + "b" * 40 + "]"
    too_long = CLAUDE_ID + "[" + "c" * 41 + "]"
    claude_file(seat, [asst(ok), asst(too_long)])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 0
    assert ok in out
    assert "c" * 41 not in out
    if json_out:
        assert json.loads(out)["ids"][0]["raw"] == [ok]


@pytest.mark.parametrize("json_out", [False, True])
def test_19_long_claude_family_lineage_is_bounded(seat, capsys, json_out):
    """The lineage is derived from the id's own text for a claude- id; a very long one must not reach the output."""
    claude_file(seat, [asst("claude-" + "a" * 5000 + "-4-7")])
    code, out = run(seat, capsys, json_out=json_out)
    assert "a" * 200 not in out
    assert len(out) < 4000


def test_20_since_day_is_inside_the_window_the_day_before_is_not(seat, capsys):
    """--since D is the first day of the window: a row dated D is in, a row dated D-1 goes to the older line."""
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR, 10), asst("zz-older-id", 11)])
    code, out = run(seat, capsys, "--since", day(10), json_out=True)
    rep = json.loads(out)
    assert [(r["id"], r["rows"], r["first"]) for r in rep["ids"]] == [(UNMAPPED_NEIGHBOUR, 1, day(10))]
    assert rep["older_than_window_distinct"] == 1
    assert code == 3


def test_21_default_window_is_today_minus_30_through_today(seat, capsys):
    """The default window is 31 calendar dates: day-30 is in, day-31 is not."""
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR, 30), asst("zz-older-id", 31)])
    code, out = run(seat, capsys, json_out=True)
    rep = json.loads(out)
    assert rep["window"]["start"] == day(30) and rep["window"]["end"] == day(0)
    assert [(r["id"], r["first"]) for r in rep["ids"]] == [(UNMAPPED_NEIGHBOUR, day(30))]
    assert rep["older_than_window_distinct"] == 1
    flat = " ".join(tool.__doc__.split())
    assert "today minus 30 days through today inclusive, which is 31 calendar dates" in flat
    with pytest.raises(SystemExit):
        tool.main(["--help"])
    assert "31 calendar dates" in " ".join(capsys.readouterr().out.split())


def test_22_fixture_date_is_per_id_and_field(seat, capsys):
    """The same unmapped id read in two fields on different days: each fixture line carries its own field's date."""
    claude_file(seat, [asst(UNMAPPED_NEIGHBOUR, 8), asst(UNMAPPED_NEIGHBOUR, 2)])
    codex_file(seat, [turn(UNMAPPED_NEIGHBOUR, 6)])
    code, out = run(seat, capsys, json_out=True)
    assert code == 3
    assert sorted(json.loads(out)["fixture_lines"]) == sorted([
        f"{UNMAPPED_NEIGHBOUR}\tmessage.model, read {day(8)}",
        f"{UNMAPPED_NEIGHBOUR}\tturn_context.payload.model, read {day(6)}"])


def test_23_glob_characters_in_a_root_name_are_literal(seat, capsys):
    """A root named like a glob class (r[1]) must be read, not matched as a pattern (a false clean otherwise)."""
    claude = seat["root"] / "r[1]"
    codex = seat["root"] / "c[1]"
    write(claude / "proj" / "sess.jsonl", [asst(UNMAPPED_NEIGHBOUR)])
    write(claude / "proj" / "sess" / "subagents" / "agent-1.jsonl", [asst(UNMAPPED_NEIGHBOUR)])
    write(codex / "2026" / "01" / "01" / "rollout-1.jsonl", [turn(GPT)])
    code, out = run({"claude": claude, "codex": codex}, capsys, json_out=True)
    rep = json.loads(out)
    assert rep["files_per_role"] == {"claude": 1, "claude-subagents": 1, "codex": 1}
    assert {r["id"] for r in rep["ids"]} == {UNMAPPED_NEIGHBOUR, GPT}
    assert code == 3


# -- #5319 slice A: the two survivor cells named by the design read (the printer rule now lives in
# engram_signature.py; this tool imports it, behaviour unchanged).

@pytest.mark.parametrize("json_out", [False, True])
@pytest.mark.parametrize("empty", ["[]", " []"])
def test_24_an_empty_bracket_suffix_is_accepted_as_a_raw_form(seat, capsys, json_out, empty):
    """`_RAW_RE` allows 0 to 40 bracket characters, so `id[]` and `id []` are shown raw beside the stripped id.
    Pins the lower bound: a regex that needs one bracket character would drop the raw form."""
    raw = CLAUDE_ID + empty
    claude_file(seat, [asst(raw)])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 0
    if json_out:
        assert json.loads(out)["ids"][0]["raw"] == [raw]
    else:
        assert raw in out


@pytest.mark.parametrize("json_out", [False, True])
def test_25_the_lineage_bound_is_exactly_120_each_side(seat, capsys, monkeypatch, json_out):
    """`_LINEAGE_SHOWN_RE`: 120 characters on each side of the colon are shown, 121 on either side prints the
    sha placeholder.  A table row is the way to get a lineage of an exact length."""
    cases = [("bnd-120-120", "a" * 120, "b" * 120, True),
             ("bnd-121-120", "a" * 121, "b" * 120, False),
             ("bnd-120-121", "a" * 120, "b" * 121, False)]
    for mid, prov, fam, _shown in cases:
        monkeypatch.setitem(engram_trust._NON_CLAUDE_MODEL_TABLE, mid, (prov, fam, "1"))
    claude_file(seat, [asst(mid) for mid, *_ in cases])
    code, out = run(seat, capsys, json_out=json_out)
    assert code == 0
    if json_out:
        got = {r["id"]: r["lineage"] for r in json.loads(out)["ids"]}
        for mid, prov, fam, shown in cases:
            if shown:
                assert got[mid] == f"{prov}:{fam}"
            else:
                assert got[mid].startswith("<withheld lineage sha256:") and prov not in got[mid]
    else:
        assert f"{'a' * 120}:{'b' * 120}" in out
        assert out.count("<withheld lineage sha256:") == 2
        assert "a" * 121 not in out and "b" * 121 not in out
