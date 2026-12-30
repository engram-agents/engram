"""The blocking gate of the lesson-tripwire hook (engram #3945).

The hook refuses a call only where the printed retry works: an ENGRAM tool that carries a
`payload_json` object, on a harness that can deny, with no valid `override_lesson` in that object.

The cells drive the hook as a PROCESS (stdin JSON), with a temporary ENGRAM_HOME holding a sqlite
store of lesson rows, and a copied runtime whose platform.json names the harness.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ENGRAM = PROJECT_ROOT / "src" / "engram"
HOOK_FILE = "engram-lesson-tripwire-hook.py"

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

PREFIXES = ("mcp__plugin_engram_engram__", "mcp__engram__")
TOOL = "mcp__plugin_engram_engram__engram_add_observation"
LEDGER = "lesson-prevention-ledger.jsonl"
PLACEHOLDER = "<your reason>"


# --- layout -----------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def runtime_template(tmp_path_factory):
    """The source runtime copied into the plugin's flattened shape (hooks/ beside the modules)."""
    rt = tmp_path_factory.mktemp("rt-template") / "rt"
    (rt / "hooks").mkdir(parents=True)
    for f in SRC_ENGRAM.glob("*.py"):
        shutil.copy(f, rt / f.name)
    shutil.copytree(SRC_ENGRAM / "tools", rt / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    for f in (SRC_ENGRAM / "hooks" / "claude").glob("*.py"):
        shutil.copy(f, rt / "hooks" / f.name)
    return rt


class Box:
    def __init__(self, tmp: Path, template: Path, platform: str | None = "claude-code"):
        self.tmp = tmp
        self.rt = tmp / "rt"
        shutil.copytree(template, self.rt)
        if platform is not None:
            (self.rt / "platform.json").write_text(json.dumps({"platform": platform}))
        self.home = tmp / "eh"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps(
            {"auto_surface": {"in_turn_recall": {"enabled": False}}}))
        conn = sqlite3.connect(self.home / "knowledge.db")
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, claim TEXT, is_current INT, "
                     "memory_status TEXT, metadata TEXT, recall_summary TEXT)")
        conn.commit()
        conn.close()

    def lesson(self, lesson_id: str, pattern: str, kind: str = "blocking"):
        meta = {"situation_pattern": pattern, "scaffolding_nudge": f"NUDGE-{lesson_id}"}
        if kind != "advisory":
            meta["prevention_type"] = kind
        conn = sqlite3.connect(self.home / "knowledge.db")
        conn.execute("INSERT INTO nodes (id, type, claim, is_current, memory_status, metadata) "
                     "VALUES (?, 'lesson', 'claim', 1, 'active', ?)", (lesson_id, json.dumps(meta)))
        conn.commit()
        conn.close()

    def run(self, payload: dict) -> "Result":
        env = {k: v for k, v in os.environ.items()
               if k not in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT", "CODEX_PLUGIN_ROOT", "PYTHONPATH")}
        env.update(ENGRAM_HOME=str(self.home), HOME=str(self.tmp), ENGRAM_NO_EMBEDDINGS="1")
        proc = subprocess.run(
            [sys.executable, str(self.rt / "hooks" / HOOK_FILE)], input=json.dumps(payload),
            capture_output=True, text=True, env=env, cwd=str(self.tmp), timeout=60)
        return Result(proc)

    def rows(self) -> list:
        p = self.home / LEDGER
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def fires(self) -> list:
        """Ledger rows of lesson matches (the auto-demotion signal rows left out)."""
        return [r for r in self.rows() if r.get("mode") != "auto_demoted_lease"]

    def seed_overrides(self, lesson_id: str, n: int = 2):
        with open(self.home / LEDGER, "a") as f:
            for _ in range(n):
                f.write(json.dumps({"ts": time.time(), "lesson_id": lesson_id, "mode": "blocking",
                                    "override_present": True}) + "\n")


class Result:
    def __init__(self, proc):
        assert proc.returncode == 0, (proc.returncode, proc.stderr)
        self.stdout, self.stderr = proc.stdout, proc.stderr
        hso = json.loads(proc.stdout)["hookSpecificOutput"] if proc.stdout.strip() else {}
        self.denied = hso.get("permissionDecision") == "deny"
        self.reason = hso.get("permissionDecisionReason", "")
        self.context = hso.get("additionalContext", "")

    def override_line(self) -> list:
        """The list in the one line to copy, taken OUT OF THE REFUSAL TEXT."""
        lines = [ln for ln in self.reason.splitlines() if ln.startswith('"override_lesson":')]
        assert len(lines) == 1, self.reason
        return json.loads("{" + lines[0] + "}")["override_lesson"]


@pytest.fixture
def box(tmp_path, runtime_template):
    return Box(tmp_path, runtime_template)


def call(payload, tool: str = TOOL, **dumps) -> dict:
    return {"session_id": "s1", "tool_name": tool,
            "tool_input": {"payload_json": json.dumps(payload, **dumps)}}


def filled(entries: list, reason: str = "checked, it is correct") -> list:
    return [e.replace(PLACEHOLDER, reason) for e in entries]


# --- T1 / T2: the printed retry works ----------------------------------------------------------------


@pytest.mark.parametrize("prefix", PREFIXES)
def test_t1_denied_then_the_printed_retry_is_let_through(box, prefix):
    box.lesson("ls_0001", "zebrafoo")
    tool = prefix + "engram_add_observation"
    first = box.run(call({"claim": "zebrafoo"}, tool))
    assert first.denied
    assert "ls_0001" in first.reason and "NUDGE-ls_0001" in first.reason and "'zebrafoo'" in first.reason
    assert "payload_json" in first.reason and "this call only" in first.reason
    assert first.override_line() == ["ls_0001: <your reason>"]
    before = len(box.rows())
    retry = box.run(call({"claim": "zebrafoo", "override_lesson": filled(first.override_line())}, tool))
    assert not retry.denied
    assert "NUDGE-ls_0001" in retry.context
    new = box.rows()[before:]
    assert len(new) == 1
    assert new[0]["override_present"] is True and new[0]["override_reason"] == "checked, it is correct"
    assert "denied" not in new[0]


@pytest.mark.parametrize("pattern,payload,dumps", [
    ("zebrafoo", {"claim": "zebrafoo", "b": 1}, {"indent": 4}),
    (r'zebra\\",\\"b', {"a": "zebra", "b": 1}, {"indent": 2}),   # only the compact form matches
    ("façade", {"claim": "a façade"}, {"ensure_ascii": True}),
    ("façade", {"claim": "a façade — é"}, {"ensure_ascii": False}),
    ("zebra-nested", {"items": [{"deep": {"claim": "zebra-nested"}}]}, {}),
], ids=["spaced", "spacing-sensitive-pattern", "non-ascii-escaped", "non-ascii-raw", "nested"])
def test_t2_spaces_non_ascii_and_nested_values(box, pattern, payload, dumps):
    box.lesson("ls_0001", pattern)
    first = box.run(call(payload, **dumps))
    assert first.denied, first.context
    retry = box.run(call({**payload, "override_lesson": filled(first.override_line(), "vérifié")}, **dumps))
    assert not retry.denied, retry.reason
    assert box.rows()[-1]["override_reason"] == "vérifié"


# --- T3 / T4: no refusal where it could not be answered ------------------------------------------------


@pytest.mark.parametrize("tool,tool_input", [
    ("Bash", {"command": "echo zebrafoo"}),
    ("Agent", {"subagent_type": "x", "description": "d", "prompt": "zebrafoo"}),
    ("mcp__other__send", {"payload_json": json.dumps({"claim": "zebrafoo"})}),
    ("mcp__plugin_umwelt_umwelt__send_crossing", {"payload_json": json.dumps({"claim": "zebrafoo"})}),
    ("mcp__x__mcp__engram__t", {"payload_json": json.dumps({"claim": "zebrafoo"})}),
    ("mcp__engram__engram_inspect", {"node_id": "zebrafoo"}),
    (TOOL, {"payload_json": 7, "x": "zebrafoo"}),
    (TOOL, {"payload_json": {"claim": "zebrafoo"}}),
    (TOOL, {"payload_json": "{not json zebrafoo"}),
    (TOOL, {"payload_json": json.dumps(["zebrafoo"])}),
    (TOOL, {"payload_json": json.dumps("zebrafoo")}),
], ids=["bash", "agent", "other-server", "umwelt", "prefix-as-substring", "no-payload", "payload-int",
        "payload-object", "payload-not-json", "payload-list", "payload-string"])
def test_t3_not_escape_capable_is_never_denied_and_shows_the_nudge(box, tool, tool_input):
    box.lesson("ls_0001", "zebrafoo")
    r = box.run({"session_id": "s1", "tool_name": tool, "tool_input": tool_input})
    assert not r.denied, r.reason
    assert "NUDGE-ls_0001" in r.context
    assert all("denied" not in row for row in box.rows())


@pytest.mark.parametrize("tool", ["engram_diagnose", "engram_focus_sets", "engram_list_focused"])
def test_t3_a_tool_without_payload_json_is_never_denied(box, tool):
    """These three take no `payload_json`, so they have nowhere to put an override (the slice 2 peer read)."""
    box.lesson("ls_0001", tool)
    r = box.run({"session_id": "s1", "tool_name": f"mcp__plugin_engram_engram__{tool}", "tool_input": {}})
    assert not r.denied, r.reason
    assert "NUDGE-ls_0001" in r.context


@pytest.mark.parametrize("platform", [None, "codex", "unreadable"])
def test_t4_a_harness_that_is_not_claude_code_is_advisory(tmp_path, runtime_template, platform):
    box = Box(tmp_path, runtime_template, platform=None if platform in (None, "unreadable") else platform)
    if platform == "unreadable":
        (box.rt / "platform.json").write_text("{not json")
    box.lesson("ls_0001", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied
    assert "NUDGE-ls_0001" in r.context


# --- T5: overrides that clear nothing ------------------------------------------------------------------


@pytest.mark.parametrize("value", [
    "ls_0001:", "ls_0001:    ", "ls_0001 no colon", "ls_0001", "ls_0002: other id", "LS_0001: other case",
    "why: ls_0001", 7, None, {"ls_0001": "r"}, [7, None], True,
    "ls_0001: <your reason>", "ls_0001:   <your reason>  ", [["ls_0001: nested list"]],
])
def test_t5_an_override_that_clears_nothing(box, value):
    box.lesson("ls_0001", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo", "override_lesson": value}))
    assert r.denied, r.context


def test_t5_the_token_in_another_field_clears_nothing(box):
    box.lesson("ls_0001", "zebrafoo")
    r = box.run(call({"claim": 'zebrafoo "override_lesson": "ls_0001: x"'}))
    assert r.denied
    nested = box.run(call({"claim": "zebrafoo", "inner": {"override_lesson": "ls_0001: x"}}))
    assert nested.denied


@pytest.mark.parametrize("value", [
    [7, "ls_0001: good entry"], "  ls_0001  :  spaced  ", "ls_0001: a: b",
])
def test_t5_a_good_entry_counts(box, value):
    box.lesson("ls_0001", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo", "override_lesson": value}))
    assert not r.denied, r.reason


# --- T6: the reason is not part of the call that is judged --------------------------------------------


def test_t6_a_reason_fires_no_other_lesson(box):
    box.lesson("ls_0001", "zebrafoo")
    box.lesson("ls_0002", "kangaroo")
    box.lesson("ls_0003", "wombat", "advisory")
    r = box.run(call({"claim": "zebrafoo", "override_lesson": "ls_0001: checked kangaroo and wombat"}))
    assert not r.denied, r.reason
    assert "NUDGE-ls_0002" not in r.context and "NUDGE-ls_0003" not in r.context
    assert [row["lesson_id"] for row in box.rows()] == ["ls_0001"]


# --- T7 / T8: every matching lesson is judged ------------------------------------------------------------


def test_t7_two_blocking_lessons_one_line(box):
    # the cell lets several overridden calls through: keep them from demoting the lessons
    (box.home / "config.json").write_text(json.dumps({
        "auto_surface": {"in_turn_recall": {"enabled": False}},
        "lessons": {"blocking_demotion": {"overrides": 100}}}))
    box.lesson("ls_0001", "zebrafoo")
    box.lesson("ls_0002", "kangaroo")
    payload = {"claim": "zebrafoo kangaroo"}
    first = box.run(call(payload))
    assert first.denied
    assert first.reason.count("- ls_0001 ") == 1 and first.reason.count("- ls_0002 ") == 1
    assert first.reason.index("- ls_0001 ") < first.reason.index("- ls_0002 ")
    assert first.override_line() == ["ls_0001: <your reason>", "ls_0002: <your reason>"]
    both = box.run(call({**payload, "override_lesson": filled(first.override_line())}))
    assert not both.denied, both.reason
    for kept, missing in (("ls_0001", "ls_0002"), ("ls_0002", "ls_0001")):
        one = box.run(call({**payload, "override_lesson": [f"{kept}: my own reason"]}))
        assert one.denied
        assert f"- {missing} " in one.reason and f"- {kept} " not in one.reason
        assert sorted(one.override_line()) == sorted([f"{kept}: my own reason", f"{missing}: <your reason>"])
        retry = box.run(call({**payload, "override_lesson": filled(one.override_line())}))
        assert not retry.denied, retry.reason


@pytest.mark.parametrize("demoted,other", [("ls_0001", "ls_0002"), ("ls_0002", "ls_0001")])
def test_t8_a_demoted_lesson_does_not_switch_off_another(box, demoted, other):
    box.lesson("ls_0001", "zebrafoo")
    box.lesson("ls_0002", "kangaroo")
    box.seed_overrides(demoted)
    r = box.run(call({"claim": "zebrafoo kangaroo"}))
    assert r.denied
    assert f"- {other} " in r.reason and f"- {demoted} " not in r.reason
    assert r.override_line() == [f"{other}: <your reason>"]
    lease = [row for row in box.rows() if row.get("mode") == "auto_demoted_lease"]
    assert [row["lesson_id"] for row in lease] == [demoted]


def test_t15_the_line_to_copy_comes_before_the_nudges(box):
    """Long nudges must not push the way out of sight."""
    for n in range(4):
        box.lesson(f"ls_000{n}", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo"}))
    assert r.denied
    line = r.reason.index('"override_lesson": [')
    assert all(line < r.reason.index(f"NUDGE-ls_000{n}") for n in range(4))
    assert line < 400


def test_t15_the_refusal_says_to_replace_an_old_key(box):
    """A second key in the same object would lose against the old one, which stands later."""
    box.lesson("ls_0001", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo", "override_lesson": "ls_0001:"}))
    assert r.denied
    assert "in place of any override_lesson already there" in r.reason


def test_t16_a_demoted_lesson_is_shown_when_only_the_decoded_text_matches(box):
    box.lesson("ls_0001", "façade")
    escaped = call({"claim": "façade"})
    assert "façade" not in escaped["tool_input"]["payload_json"]
    assert box.run(escaped).denied
    box.seed_overrides("ls_0001")
    r = box.run(escaped)
    assert not r.denied
    assert r.context.count("NUDGE-ls_0001") == 1


def test_t16_a_demoted_lesson_is_shown_beside_another_nudge(box):
    box.lesson("ls_0001", "façade")
    box.lesson("ls_0002", "zebrafoo", kind="advisory")
    box.seed_overrides("ls_0001")
    r = box.run(call({"claim": "façade zebrafoo"}))
    assert not r.denied
    assert [r.context.count(f"NUDGE-ls_000{n}") for n in (1, 2)] == [1, 1]


def test_t16_control_a_demoted_lesson_is_shown_once(box):
    box.lesson("ls_0001", "zebrafoo")
    box.seed_overrides("ls_0001")
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied
    assert r.context.count("NUDGE-ls_0001") == 1


# --- T9: the ledger and the demotion counter ----------------------------------------------------------------


def _reconcile_candidates(box) -> list:
    spec = importlib.util.spec_from_file_location(
        "reconcile_3945", SRC_ENGRAM / "tools" / "reconcile_lesson_demotions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    hook_spec = importlib.util.spec_from_file_location("hook_3945_reconcile", box.rt / "hooks" / HOOK_FILE)
    hook = importlib.util.module_from_spec(hook_spec)
    hook_spec.loader.exec_module(hook)
    hook.ENGRAM_HOME = str(box.home)
    with open(box.home / LEDGER, "a") as f:  # the tool looks only at lessons with a lease row
        f.write(json.dumps({"ts": time.time(), "lesson_id": "ls_0001", "mode": "auto_demoted_lease"}) + "\n")
    found = mod.find_candidates(db_path=box.home / "knowledge.db", ledger_path=box.home / LEDGER,
                                hook_module=hook)
    return [c["lesson_id"] for c in found]


def test_t9_a_denied_call_marks_every_matching_row(box):
    box.lesson("ls_0001", "zebrafoo")
    box.lesson("ls_0002", "kangaroo")
    box.lesson("ls_0003", "wombat", "shadow")
    assert box.run(call({"claim": "zebrafoo kangaroo wombat"})).denied
    rows = box.rows()
    assert sorted(r["lesson_id"] for r in rows) == ["ls_0001", "ls_0002", "ls_0003"]
    assert all(r["denied"] is True for r in rows)


def test_t9_overrides_on_denied_calls_do_not_demote(box):
    box.lesson("ls_0001", "zebrafoo")
    box.lesson("ls_0002", "kangaroo")
    partial = {"claim": "zebrafoo kangaroo", "override_lesson": ["ls_0001: partial"]}
    for _ in range(2):
        r = box.run(call(partial))
        assert r.denied and "- ls_0002 " in r.reason
    assert box.run(call({"claim": "zebrafoo"})).denied  # ls_0001 is not demoted
    assert _reconcile_candidates(box) == []


def test_t9_overrides_on_calls_let_through_do_demote(box):
    box.lesson("ls_0001", "zebrafoo")
    for _ in range(2):
        assert not box.run(call({"claim": "zebrafoo", "override_lesson": "ls_0001: ok"})).denied
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied and "NUDGE-ls_0001" in r.context
    assert all("denied" not in row for row in box.rows())
    assert _reconcile_candidates(box) == ["ls_0001"]


# --- T10 / T11: fail-open, and loud ------------------------------------------------------------------------------


def test_t10_a_ledger_that_cannot_be_written_does_not_stop_the_refusal(box):
    box.lesson("ls_0001", "zebrafoo")
    (box.home / LEDGER).mkdir()
    r = box.run(call({"claim": "zebrafoo"}))
    assert r.denied and "ls_0001" in r.reason


def test_t11_a_gate_that_raises_is_advisory_and_says_so(box):
    box.lesson("ls_0001", "zebrafoo")
    hook = box.rt / "hooks" / HOOK_FILE
    main_guard = 'if __name__ == "__main__":\n    main()\n'
    source = hook.read_text()
    assert source.endswith(main_guard)
    hook.write_text(source[:-len(main_guard)]
                    + "def judge_blocking_lessons(*a, **k):\n    raise RuntimeError('gate boom')\n\n\n"
                    + main_guard)
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied
    assert "NUDGE-ls_0001" in r.context
    assert "blocking_gate failed (RuntimeError)" in r.context
    assert "lesson-tripwire: blocking_gate failed: RuntimeError" in r.stderr


@pytest.mark.parametrize("bad", ["(unclosed", "a{99999999999}"], ids=["re-error", "overflow"])
def test_t11_a_bad_pattern_is_advisory_and_says_so(box, bad):
    box.lesson("ls_0001", bad)
    box.lesson("ls_0002", "zebrafoo", "advisory")
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied
    assert "NUDGE-ls_0002" in r.context
    assert "blocking_gate failed" in r.context


@pytest.mark.parametrize("bad", ["(unclosed", "a{99999999999}"], ids=["re-error", "overflow"])
def test_t11_a_bad_pattern_does_not_switch_off_a_good_one(box, bad):
    box.lesson("ls_0001", bad)
    box.lesson("ls_0002", "zebrafoo")
    r = box.run(call({"claim": "zebrafoo"}))
    assert r.denied, r.context
    assert "- ls_0002 " in r.reason
    assert "blocking_gate failed" in r.stderr


# --- T12: without the key the views are today's, byte for byte -----------------------------------------------------

_P = TOOL
# What build_match_views gave at commit af5e71a8, copied out of a run of that commit.
FROZEN_VIEWS = [
    ({"tool_name": "Bash", "tool_input": {"command": "cat <<'EOF'\nbody\nEOF"}},
     ("cat <<'EOF'\nbody\nEOF", "cat <<'EOF'\n<<HEREDOC>>\nEOF")),
    ({"tool_name": _P, "tool_input": {"payload_json": '{"claim": "h\\u00e9 ho",  "n": {"a": [1, 2]}}'}},
     ('mcp__plugin_engram_engram__engram_add_observation {"payload_json":"{\\"claim\\": \\"h\\\\u00e9 ho\\",  \\"n\\": {\\"a\\": [1, 2]}}"}',
      'mcp__plugin_engram_engram__engram_add_observation {"payload_json":"{\\"claim\\":\\"<<TEXT>>\\",\\"n\\":{\\"a\\":[1,2]}}"}')),
    ({"tool_name": "mcp__engram__engram_query", "tool_input": {"payload_json": "not json", "x": "é"}},
     ('mcp__engram__engram_query {"payload_json":"not json","x":"é"}',
      'mcp__engram__engram_query {"payload_json":"not json","x":"é"}')),
    ({"tool_name": _P, "tool_input": {"payload_json": "[1, 2]"}},
     ('mcp__plugin_engram_engram__engram_add_observation {"payload_json":"[1, 2]"}',
      'mcp__plugin_engram_engram__engram_add_observation {"payload_json":"[1,2]"}')),
    ({"tool_name": "mcp__other__send",
      "tool_input": {"payload_json": '{"a": 1, "override_lesson": "ls_0000: r"}', "body": "hello"}},
     ('mcp__other__send {"payload_json":"{\\"a\\": 1, \\"override_lesson\\": \\"ls_0000: r\\"}","body":"hello"}',
      'mcp__other__send {"payload_json":"{\\"a\\":1,\\"override_lesson\\":\\"ls_0000: r\\"}","body":"<<TEXT>>"}')),
    ({"tool_name": "mcp__engram__engram_inspect", "tool_input": {"node_id": "x"}},
     ('mcp__engram__engram_inspect {"node_id":"x"}', 'mcp__engram__engram_inspect {"node_id":"x"}')),
    ({"tool_name": "Agent", "tool_input": {"subagent_type": "s", "description": "d", "prompt": "p"}},
     ("Agent s d p", "Agent s d")),
]


def _load_source_hook(home: Path, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    spec = importlib.util.spec_from_file_location("hook_3945_source", SRC_ENGRAM / "hooks" / "claude" / HOOK_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_t12_views_without_the_key_are_unchanged(tmp_path, monkeypatch):
    mod = _load_source_hook(tmp_path, monkeypatch)
    for hook_input, expected in FROZEN_VIEWS:
        assert mod.build_match_views(hook_input) == expected, hook_input


def test_t12_views_do_not_see_the_key(tmp_path, monkeypatch):
    mod = _load_source_hook(tmp_path, monkeypatch)
    for tool in (p + "engram_add_observation" for p in PREFIXES):
        full, command = mod.build_match_views(
            call({"claim": "c", "source": "s", "override_lesson": "ls_0000: kangaroo"}, tool))
        for view in (full, command):
            assert "kangaroo" not in view and "override_lesson" not in view
        assert full == mod.build_match_target(
            call({"claim": "c", "source": "s", "override_lesson": "ls_0000: kangaroo"}, tool))
        assert "<<TEXT>>" in command


# --- T13 / T14 ---------------------------------------------------------------------------------------------------------


def test_t13_the_registry_and_the_removed_bash_form(tmp_path, monkeypatch):
    mod = _load_source_hook(tmp_path, monkeypatch)
    assert mod.ESCAPE_TOOL_PREFIXES == PREFIXES
    assert mod.DENY_HARNESSES == ("claude-code",)
    token = ("ENGRAM_" + "OVERRIDE").encode()
    holders = [str(p.relative_to(PROJECT_ROOT)) for p in SRC_ENGRAM.rglob("*")
               if p.is_file() and "__pycache__" not in p.parts and token in p.read_bytes()]
    assert holders == []


def test_t14_a_shadow_lesson_never_denies_and_writes_one_row(box):
    box.lesson("ls_0001", "zebrafoo", "shadow")
    r = box.run(call({"claim": "zebrafoo"}))
    assert not r.denied and "NUDGE-ls_0001" in r.context
    (row,) = box.rows()
    assert row["mode"] == "shadow" and "denied" not in row
