"""Contract tests for the ENGRAM model-family gate (#4596): the write block, the next-turn warning,
the shared reader, and the generated write-tool list.

Contract-first (CLAUDE.md "Contract-first tests"): every cell below was written BEFORE the implementation
and run red against the tree without it.  The spec is /home/agents-shared/halley/4596-gate-spec.md
(SPEC v1, section 3 names C1a..C12; the numbers below follow it).

Design principle: the harness detects and code writes the text, so a session on the wrong model never
speaks in the agent's voice.  The texts in this file are the spec's 2.1 / 2.2 / 2.3, written out here
independently of the hooks, so a drifting hook text fails loudly.

   R  shared reader model_of_call            C1a dormant                  C1b config anomalies
   C2 MATCH from the calling entry           C3 MISMATCH from the calling entry
   C4 every UNKNOWN code (unmapped a-d)      C5 polling                   C6 budget
   C7 read tools never blocked               C8 one source for the list   C9 both prefixes
   C10 next-turn warning                     C11 deployed layout          C12 mutation controls (PR body)
   Round 2 (spec section 7): C13 helper call found in its own file   C14 helper fallback   C15 missing / unreadable /
   invalid helper ids   C16 agent specs that can write pin no model   C17 the parent file is never read for a helper
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

from _merge_base_ref import merge_base_text_or_skip  # noqa: E402
SRC_ENGRAM = REPO / "src" / "engram"
HOOK_DIR = SRC_ENGRAM / "hooks" / "claude"
PRETOOL_FILE = HOOK_DIR / "engram-model-gate-pretool.py"
PROMPT_FILE = HOOK_DIR / "engram-model-gate-prompt.py"
GATELIB_FILE = HOOK_DIR / "_model_gatelib.py"
HOOKS_JSON = SRC_ENGRAM / "hooks" / "hooks.json"
SERVER_PY = SRC_ENGRAM / "server.py"
TOOL_LIST_JSON = SRC_ENGRAM / "model_gate_write_tools.json"
GENERATOR_FILE = SRC_ENGRAM / "tools" / "gen_model_gate_write_tools.py"
PREFIXES = ("mcp__engram__", "mcp__plugin_engram_engram__")

import engram_signature as sig  # noqa: E402

SELF = "anthropic:opus"
THIS_CALL = "This call"
PREVIOUS = "The previous reply in this session"


# ------------------------------------------------------------------ texts (spec section 2)

def _tail(self_lineage, home):
    return (f"Nothing was written. To continue: relaunch the session on a `{self_lineage}` model. If the "
            f"change of model family is deliberate, that is the human's decision: change `self_lineage` "
            f"in `{home}/config.json`. Reading memory still works.")


def deny_text(source, model_id, lineage, self_lineage, home):
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{model_id}` "
            f"(family `{lineage}`); this ENGRAM memory is locked to `{self_lineage}`. "
            + _tail(self_lineage, home))


def row_sentence(model_id):
    """#5335: the table-row remedy an own-family suffixed id gets, written here independently of the hook."""
    return (f"If `{model_id}` is your own vendor's `{SELF}` model with a suffix the gate does not know yet, "
            f"add its exact id to the model table (`_NON_CLAUDE_MODEL_TABLE` in `engram_trust.py`, a reviewed "
            f"change). ")


# ---- the printer rule (#5319, C3): the gate prints the bracket-stripped id only, and only when it fully matches
# [A-Za-z0-9._:@-]{1,120}; anything else prints as a placeholder.  Written here independently of the hook.
_STRIP_RE = re.compile(r"\[[^\]]*\]\s*$")
_SHOWN_RE = re.compile(r"[A-Za-z0-9._:@-]{1,120}")


def stripped_id(model_id):
    return _STRIP_RE.sub("", model_id.strip()).strip()


def placeholder_of(sid):
    return "<withheld id sha256:" + hashlib.sha256(sid.encode("utf-8", "replace")).hexdigest()[:12] + ">"


def shown(model_id):
    """What the gate prints for ``model_id``."""
    sid = stripped_id(model_id)
    return sid if _SHOWN_RE.fullmatch(sid) else placeholder_of(sid)


def is_shown_raw(model_id):
    return bool(_SHOWN_RE.fullmatch(stripped_id(model_id)))


NOT_SHOWN_CLAUSE = ("The id is outside the allowed form (characters or length) and is not shown; do not add a "
                    "row for it.")
OWN_TOKEN_CAP = 8


def own_tokens_clause(self_lineage):
    """The seat's own first tokens, sorted, at most OWN_TOKEN_CAP shown, each through the printer rule."""
    import engram_trust as _t
    prov = self_lineage.partition(":")[0]
    own = {prov} | ({"claude"} if prov == "anthropic" else set())
    own |= {k.split("-")[0] for k, (p, f, _v) in _t._NON_CLAUDE_MODEL_TABLE.items() if f"{p}:{f}" == self_lineage}
    toks = sorted(own)
    cut = [f"`{shown(t)}`" for t in toks[:OWN_TOKEN_CAP]]
    more = f", and {len(toks) - OWN_TOKEN_CAP} more" if len(toks) > OWN_TOKEN_CAP else ""
    return ", ".join(cut) + more


def reason_a(model_id, provider, self_lineage):
    return (f"The id's provider is `{shown(provider)}`, not this seat's provider "
            f"`{self_lineage.partition(':')[0]}`.")


def reason_c(model_id, self_lineage):
    first = stripped_id(model_id).split("-")[0]
    return (f"The id's first token `{shown(first)}` is not one of this seat's own first tokens "
            f"({own_tokens_clause(self_lineage)}).")


def reason_d(self_lineage):
    return f"The family word `{shown(self_lineage.partition(':')[2])}` is not a token of the id."


def reason_cd(model_id, self_lineage):
    """Branch c-foreign when the family word is a ``-`` token of the id, else branch d."""
    fam = self_lineage.partition(":")[2].split("-")
    toks = stripped_id(model_id).split("-")
    present = any(toks[i:i + len(fam)] == fam for i in range(len(toks) - len(fam) + 1))
    return reason_c(model_id, self_lineage) if present else reason_d(self_lineage)


def deny_unmapped_text(source, model_id, self_lineage, home, provider="anthropic"):
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{shown(model_id)}`, "
            f"which the gate does not recognise as family `{self_lineage}`. "
            f"{reason_a(model_id, provider, self_lineage)} " + _tail(self_lineage, home))


def table_row_sentence(model_id, self_lineage):
    s = (f"If `{shown(model_id)}` is your own vendor's `{self_lineage}` model and the gate does not know it "
         f"yet, add its exact id to the model table (`_NON_CLAUDE_MODEL_TABLE` in `engram_trust.py`, a "
         f"reviewed change).")
    return s if is_shown_raw(model_id) else s + " " + NOT_SHOWN_CLAUSE


def deny_unmapped_c_text(source, model_id, self_lineage, home):
    """Branches (c) and (d) deny: the branch's own reason, then the remedies in the order relaunch, table row,
    human's lineage decision.  (Round 9: branch (d) carries the same remedies; branch (a) keeps
    `deny_unmapped_text`.)  #5319: the reason clause sits beside the remedy."""
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{shown(model_id)}`, "
            f"which the gate does not recognise as family `{self_lineage}`. "
            f"{reason_cd(model_id, self_lineage)} Nothing was written. To continue: "
            f"relaunch the session on a `{self_lineage}` model. {table_row_sentence(model_id, self_lineage)} "
            f"If the change of model family is deliberate, that is the human's decision: change "
            f"`self_lineage` in `{home}/config.json`. Reading memory still works.")


def notice_unmapped_text(source, model_id, self_lineage, helper=None):
    """#5319 C1/L1: the unmapped_model notice names the id, says it is not in the model table, names the
    remedy; same lead as the denies (``helper`` = (agent_type, agent_id))."""
    if helper:
        at, aid = helper
        lead = ("This call came from a" if source == THIS_CALL else "The previous reply of a")
        lead += f" helper agent (`{at}`, id `{aid}`) running on model"
    else:
        lead = f"{source} came from model"
    s = (f"ENGRAM model-family gate: this write went through UNVERIFIED (`unmapped_model`): {lead} "
         f"`{shown(model_id)}`, which is not in the model table, so the gate cannot map it to a family; it was "
         f"allowed because the id's name fits this seat's `{self_lineage}`. If it is your own vendor's model, "
         f"the remedy is a reviewed row for its exact id in `_NON_CLAUDE_MODEL_TABLE` (`engram_trust.py`).")
    return s if is_shown_raw(model_id) else s + " " + NOT_SHOWN_CLAUSE


def unverified_text(code):
    return (f"ENGRAM model-family gate: this write went through UNVERIFIED (`{code}`): the gate could "
            f"not confirm which model made the call.")


def warning_text(model_id, lineage, self_lineage):
    return (f"ENGRAM model-family gate: the last reply in this session came from model `{model_id}` "
            f"(family `{lineage}`), but this ENGRAM memory is locked to `{self_lineage}`. ENGRAM writes "
            f"are blocked while this holds. Per the identity rule: stop autonomous and loop work, and "
            f"tell the human which model this is and which family the memory is locked to. Relaunching "
            f"on `{self_lineage}`, or changing `self_lineage` in the config, is the human's decision.")


# ------------------------------------------------------------------ helpers

def asst(model, text="hello"):
    return {"type": "assistant", "message": {"role": "assistant", "model": model,
                                              "content": [{"type": "text", "text": text}]}}


def call_row(model, tool_use_id, name="mcp__engram__engram_add_observation", extra_blocks=()):
    blocks = [{"type": "text", "text": "ok"}, *extra_blocks,
              {"type": "tool_use", "id": tool_use_id, "name": name, "input": {}}]
    msg = {"role": "assistant", "content": blocks}
    if model is not None:
        msg["model"] = model
    return {"type": "assistant", "message": msg}


def result_row(tool_use_id):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_use_id, "content": "done"}]}}


def attach(model_id, name="Some Model"):
    return {"type": "attachment", "attachment": {"type": "model",
                                                  "identity": {"modelId": model_id, "marketingName": name}}}


def turn_ctx(model):
    return {"type": "turn_context", "payload": {"model": model}}


def user(text="hi"):
    return {"type": "user", "message": {"role": "user", "content": text}}


def write_jsonl(path: Path, rows) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def append_jsonl(path: Path, row) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
        fh.flush()


def set_lineage(h: Path, value):
    cfg = {} if value is None else {"self_lineage": value}
    (h / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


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
def hook(isolate_hook_loads):
    return _load(PRETOOL_FILE, "engram_model_gate_pretool_under_test")


@pytest.fixture()
def prompt(isolate_hook_loads):
    return _load(PROMPT_FILE, "engram_model_gate_prompt_under_test")


@pytest.fixture()
def fast(hook, monkeypatch):
    """A short poll budget, for cells whose point is the FALLBACK (the real 1.0 s is pinned in C6)."""
    monkeypatch.setattr(hook, "BUDGET_S", 0.12)
    monkeypatch.setattr(hook, "STEP_S", 0.01)
    return hook


def pay(tool="mcp__engram__engram_add_observation", tid="toolu_01", tpath=None, session="s1"):
    p = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool, "tool_use_id": tid,
         "tool_input": {}}
    if tpath is not None:
        p["transcript_path"] = str(tpath)
    return p


TRAILER_RE = re.compile(r"\A▸ \d+ shown · \d+ cut\n")


def out(res, trailer=True):
    """(permissionDecision | 'allow-context', text) of a pretool decision (None result = silent allow).

    An allow-with-context notice from site A (`_unverified`) is rendered by `_hooklib.emit_context`, which
    puts ONE trailer line first.  `trailer=True` (the default) asserts it is there and strips exactly that one
    line, so the cells keep comparing the notice text for EQUALITY.  Site B (`_emit_import_failure`, the
    stdlib-only path) has no trailer: its cells pass `trailer=False` and compare the raw text."""
    if res is None:
        return None, ""
    o = res["hookSpecificOutput"]
    assert o["hookEventName"] == "PreToolUse"
    if "permissionDecision" in o:
        return o["permissionDecision"], o["permissionDecisionReason"]
    text = o["additionalContext"]
    if trailer:
        m = TRAILER_RE.match(text)
        assert m, f"site A notice lacks the emit_context trailer line: {text!r}"
        text = text[m.end():]
    else:
        assert not TRAILER_RE.match(text), f"site B notice unexpectedly carries a trailer: {text!r}"
    return "allow-context", text


def server_tools():
    """{registered tool name: readOnlyHint value or None}, read from server.py's decorators by this
    test's OWN parse (independent of the generator)."""
    tree = ast.parse(SERVER_PY.read_text(encoding="utf-8"))
    found = {}
    for n in ast.walk(tree):
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in n.decorator_list:
            if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
                    and isinstance(d.func.value, ast.Name) and d.func.value.id == "mcp"):
                continue
            kw = {k.arg: k.value for k in d.keywords}
            name = n.name
            if isinstance(kw.get("name"), ast.Constant):
                name = kw["name"].value
            ro = None
            ann = kw.get("annotations")
            if isinstance(ann, ast.Dict):
                for k, v in zip(ann.keys, ann.values):
                    if isinstance(k, ast.Constant) and k.value == "readOnlyHint" and isinstance(v, ast.Constant):
                        ro = v.value
            found[name] = ro
    return found


def run_hook(h, payload, hook_file, plugin_root=None, cwd=None, raw_stdin=None):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env["ENGRAM_HOME"] = str(h)
    if plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    stdin = raw_stdin if raw_stdin is not None else json.dumps(payload)
    return subprocess.run([sys.executable, str(hook_file)], input=stdin, text=True, capture_output=True,
                          env=env, cwd=cwd, timeout=60)


def copy_runtime(root: Path) -> None:
    """What the build puts at the plugin root: the runtime modules, the data file, tools/."""
    for f in list(SRC_ENGRAM.glob("*.py")) + list(SRC_ENGRAM.glob("*.json")):
        shutil.copy2(f, root / f.name)
    shutil.copytree(SRC_ENGRAM / "tools", root / "tools", ignore=shutil.ignore_patterns("__pycache__"))


def copy_hooks_flat(root: Path) -> None:
    (root / "hooks").mkdir(parents=True, exist_ok=True)
    for f in HOOK_DIR.glob("*.py"):
        shutil.copy2(f, root / "hooks" / f.name)


# ====================================================================== R: shared reader

def test_r01_finds_the_calling_row_and_returns_its_model(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), call_row("claude-sonnet-5-5", "toolu_A")])
    assert sig.model_of_call(t, "toolu_A", 0.2, 0.01) == ("claude-sonnet-5-5", "calling_entry", None)


def test_r02_the_id_must_be_a_tool_use_block_of_an_assistant_row(tmp_path):
    """The bytes prefilter hits the tool_result row and a longer id; neither is the calling entry."""
    rows = [asst("claude-opus-5-5"), call_row("claude-sonnet-5-5", "toolu_10"), result_row("toolu_1")]
    t = write_jsonl(tmp_path / "t.jsonl", rows)
    mid, source, reason = sig.model_of_call(t, "toolu_1", 0.1, 0.01)
    assert (mid, source, reason) == ("claude-sonnet-5-5", "fallback_newest_row", None)  # fell back; not the _10 row


def test_r03_the_row_appended_late_is_found_by_polling(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    threading.Timer(0.15, append_jsonl, (t, call_row("claude-sonnet-5-5", "toolu_B"))).start()
    assert sig.model_of_call(t, "toolu_B", 1.0, 0.01) == ("claude-sonnet-5-5", "calling_entry", None)


def test_r04_budget_expiry_falls_back_to_the_newest_model_row(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    t0 = time.monotonic()
    assert sig.model_of_call(t, "toolu_never", 0.2, 0.01) == ("claude-opus-5-5", "fallback_newest_row", None)
    assert 0.2 <= time.monotonic() - t0 < 0.2 + 0.4


def test_r05_a_calling_row_larger_than_the_window_cannot_be_found_and_ends_in_the_fallback(tmp_path):
    big = call_row("claude-sonnet-5-5", "toolu_BIG", extra_blocks=[{"type": "text", "text": "x" * 300_000}])
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), big])
    mid, source, reason = sig.model_of_call(t, "toolu_BIG", 0.1, 0.01)
    assert source == "fallback_newest_row" and mid is None and reason == "window_exceeded"


def test_r06_a_calling_row_with_no_usable_model_is_no_model_row_at_once(tmp_path):
    for model in (None, "<synthetic>", "  "):
        t = write_jsonl(tmp_path / "t.jsonl", [user(), call_row(model, "toolu_C")])
        t0 = time.monotonic()
        assert sig.model_of_call(t, "toolu_C", 5.0, 0.01) == (None, "calling_entry", "no_model_row")
        assert time.monotonic() - t0 < 1.0, "a found row without a model must not wait out the budget"


def test_r07_nothing_found_and_no_row_at_all_is_budget_expired_no_row(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [user()])
    assert sig.model_of_call(t, "toolu_never", 0.1, 0.01) == (None, "fallback_newest_row", "budget_expired_no_row")


def test_r08_never_raises_and_every_failure_is_a_reason(tmp_path):
    assert sig.model_of_call(tmp_path / "nope.jsonl", "toolu_x", 0.1, 0.01) == (
        None, "fallback_newest_row", "transcript_not_found")
    assert sig.model_of_call(tmp_path, "toolu_x", 0.1, 0.01) == (None, "fallback_newest_row", "transcript_unreadable")
    assert sig.model_of_call(None, "toolu_x", 0.1, 0.01)[2] == "transcript_path_missing"
    assert sig.model_of_call("", "toolu_x", 0.1, 0.01)[2] == "transcript_path_missing"
    for junk in (123, object()):
        assert sig.model_of_call(junk, "toolu_x", 0.1, 0.01)[0] is None
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    assert sig.model_of_call(t, None, 0.1, 0.01) == ("claude-opus-5-5", "fallback_newest_row", None)
    assert sig.model_of_call(t, "", 0.1, 0.01) == ("claude-opus-5-5", "fallback_newest_row", None)
    mixed = write_jsonl(tmp_path / "m.jsonl", [asst("claude-opus-5-5"), turn_ctx("gpt-6.1-sol")])
    assert sig.model_of_call(mixed, "toolu_x", 0.1, 0.01) == (None, "fallback_newest_row", "mixed_harness")
    # a nonsense budget and step: no raise, no wait, the fallback answer
    assert sig.model_of_call(t, "toolu_x", "bad", None) == ("claude-opus-5-5", "fallback_newest_row", None)


def test_r09_unmapped_fallback_id_is_returned_with_its_reason(tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("mystery-1")])
    assert sig.model_of_call(t, "toolu_x", 0.1, 0.01) == ("mystery-1", "fallback_newest_row", "unmapped_model")


# -- the tail reader kept from #4613 (the window rules the fallback stands on)

def test_r10_read_model_tail_window_rules(tmp_path):
    a = asst("claude-opus-5-5")
    t = write_jsonl(tmp_path / "t.jsonl", [a, user("p" * 3000), asst("claude-sonnet-5-5")])
    full = t.stat().st_size
    assert sig.read_model_tail(t, full).model_id == "claude-sonnet-5-5"
    res = sig.read_model_tail(t, len(json.dumps(asst("claude-sonnet-5-5"))) + 10)
    assert res.model_id == "claude-sonnet-5-5"
    res = sig.read_model_tail(t, 50)
    assert res.model_id is None and res.reason == "window_exceeded"
    assert sig.read_model_tail(tmp_path / "nope", 100).reason == "transcript_not_found"
    assert sig.read_model_tail(tmp_path, 100).reason == "transcript_unreadable"


def test_r10b_read_model_tail_refusals_on_the_shared_read(tmp_path, monkeypatch):
    """#4635: read_model_tail now shares its bounded read with the calling-entry scan, so its refusal
    reasons are pinned here directly: a FIFO (no hang), a path under a regular file, a zero or negative
    window, and an OSError mid-read (ENOENT -> not found, any other errno -> unreadable)."""
    import errno
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert sig.read_model_tail(fifo, 100).reason == "transcript_unreadable"
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    assert sig.read_model_tail(t / "x", 100).reason == "transcript_not_found"
    assert sig.read_model_tail(t, 0).reason == "window_exceeded"
    assert sig.read_model_tail(t, -5).reason == "window_exceeded"
    real_fstat = os.fstat
    for err, want in ((errno.ENOENT, "transcript_not_found"), (errno.EIO, "transcript_unreadable")):
        def boom(fd, _err=err):
            raise OSError(_err, os.strerror(_err))
        monkeypatch.setattr(os, "fstat", boom)
        assert sig.read_model_tail(t, 100).reason == want
        monkeypatch.setattr(os, "fstat", real_fstat)
    assert sig.read_model_tail(t, t.stat().st_size).model_id == "claude-opus-5-5"  # control: the patch is gone


def _first_line_decides(path, total):
    first = json.dumps(asst("claude-opus-5-5")) + "\n"
    pad = total - len(first.encode()) - len(json.dumps(user("")) + "\n")
    assert pad >= 0
    path.write_text(first + json.dumps(user("p" * pad)) + "\n", encoding="utf-8")
    assert path.stat().st_size == total
    return path


def test_r11_window_boundary_exactly_the_bound_reads_the_first_line_whole(tmp_path):
    n = sig.read_model_tail(_first_line_decides(tmp_path / "a.jsonl", 4096), 4096)
    assert (n.model_id, n.reason) == ("claude-opus-5-5", None)


def test_r12_window_boundary_one_byte_over_discards_the_partial_first_line(tmp_path):
    n = sig.read_model_tail(_first_line_decides(tmp_path / "b.jsonl", 4097), 4096)
    assert (n.model_id, n.reason) == (None, "window_exceeded")


def _boundary_transcript(path, calling_plus_newest):
    """[filler][calling row, sonnet, tool_use toolu_EDGE][newest row, opus] with len(calling) + len(newest)
    == ``calling_plus_newest`` bytes, so the file size is ``len(filler) + calling_plus_newest`` and the window
    start (size - CALL_WINDOW_BYTES) falls at a chosen byte of the calling row."""
    newest = json.dumps(asst("claude-opus-5-5")) + "\n"
    def calling_of(pad):
        return json.dumps(call_row("claude-sonnet-5-5", "toolu_EDGE", extra_blocks=[{"type": "text", "text": "x" * pad}]))

    calling = calling_of(calling_plus_newest - len(calling_of(0) + "\n") - len(newest))
    path.write_text(json.dumps(user("f")) + "\n" + calling + "\n" + newest, encoding="utf-8")
    return path


def test_r15_the_calling_scan_window_edge_is_exact_through_model_of_call(tmp_path):
    """The window the CALLING-ROW scan reads (``_read_window``) is the same bounded read ``read_model_tail``
    uses (``_read_window_sized``, shared since #4635), and r11/r12 pin it only through the tail reader.  Here the calling row begins at byte s of the file and the window starts at
    s - 1 (the newline before it): the row is found whole.  Mutation: a window 100 bytes smaller starts inside
    the row, the row is lost, the fallback answers (opus) -> red."""
    w = sig.CALL_WINDOW_BYTES
    t = _boundary_transcript(tmp_path / "a.jsonl", w - 1)
    assert t.stat().st_size - w == len(json.dumps(user("f")) + "\n") - 1
    assert sig.model_of_call(t, "toolu_EDGE", 0.0, 0.01) == ("claude-sonnet-5-5", "calling_entry", None)


def test_r16_the_calling_scan_discards_the_first_line_of_a_truncated_window(tmp_path):
    """One byte more and the window starts exactly at the calling row's first byte: a window that does not
    start at offset 0 drops its first line (the partial-line rule), so the row is not found and the fallback
    answers.  Mutation: keep the first line -> the row is found (sonnet) -> red."""
    w = sig.CALL_WINDOW_BYTES
    t = _boundary_transcript(tmp_path / "b.jsonl", w)
    assert t.stat().st_size - w == len(json.dumps(user("f")) + "\n")
    assert sig.model_of_call(t, "toolu_EDGE", 0.0, 0.01) == ("claude-opus-5-5", "fallback_newest_row", None)


def test_r17_two_rows_with_one_tool_use_id_the_newest_wins(tmp_path):
    """A transcript can carry one id twice (a resumed or replayed turn).  The newest matching row is the
    call being made.  Mutation: scan oldest first -> the older row's model (sonnet) -> red."""
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_DUP"), user(),
                                           call_row("claude-opus-5-5", "toolu_DUP")])
    assert sig.model_of_call(t, "toolu_DUP", 0.0, 0.01) == ("claude-opus-5-5", "calling_entry", None)


def test_r13_tail_and_whole_file_parsers_agree_on_small_transcripts(tmp_path):
    cases = {
        "opus": [asst("claude-opus-5-5")],
        "attach_over_asst": [attach("claude-fable-5-2", "Fable"), asst("claude-opus-5-5")],
        "newest_asst": [asst("claude-opus-5-5"), asst("claude-sonnet-5-5")],
        "synthetic_skipped": [asst("claude-sonnet-5-5"), asst("<synthetic>")],
        "codex": [turn_ctx("gpt-6.1-sol")],
        "mixed": [asst("claude-opus-5-5"), turn_ctx("gpt-6.1-sol")],
        "unmapped": [asst("mystery-1")],
        "no_rows": [user()],
        "placeholder_only": [asst("<synthetic>")],
    }
    for name, rows in cases.items():
        t = write_jsonl(tmp_path / f"{name}.jsonl", rows)
        try:
            whole = ("ok", sig._read_model(t))
        except sig._Refusal as r:
            whole = ("refused", r.code)
        res = sig.read_model_tail(t, 1 << 20)
        tail = ("ok", (res.model_id, res.marketing_name)) if res.reason is None else ("refused", res.reason)
        if whole[0] == "refused":
            expect = {"no_usable_model": "no_model_row"}.get(whole[1], whole[1])
            assert tail == ("refused", expect), (name, whole, tail)
        else:
            assert tail == whole, (name, whole, tail)


def test_r14_unknown_refusal_code_maps_to_internal_error(tmp_path, monkeypatch):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])

    def boom(rows, transcript):
        raise sig._Refusal("model", "something new", code="brand_new_code")

    monkeypatch.setattr(sig, "_model_from_rows", boom)
    assert sig.read_model_tail(t, 1 << 20).reason == "internal_error"


# ====================================================================== C1a / C1b: config

@pytest.mark.parametrize("cfg", ["absent_file", {}, {"self_lineage": ""}, {"self_lineage": "   "},
                                 {"self_lineage": None}, {"other": 1}])
def test_c1a_dormant_is_silent_for_any_model(hook, home, tmp_path, cfg):
    cp = home / "config.json"
    cp.unlink()
    if cfg != "absent_file":
        cp.write_text(json.dumps(cfg), encoding="utf-8")
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "mystery-1"):
        t = write_jsonl(tmp_path / "t.jsonl", [call_row(model, "toolu_01")])
        assert hook.decide(pay(tpath=t), home) is None, (cfg, model)


@pytest.mark.parametrize("body", ["{not json", "", "[1, 2]", "null"])
def test_c1b_config_not_json_or_not_an_object_is_unverified_never_silent(hook, home, tmp_path, body):
    (home / "config.json").write_text(body, encoding="utf-8")
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("config_unreadable"))


def test_c1b_config_that_is_a_directory_is_unreadable(hook, home, tmp_path):
    (home / "config.json").unlink()
    (home / "config.json").mkdir()
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("config_unreadable"))


@pytest.mark.parametrize("bad", ["opus", "Anthropic:Opus", "anthropic:", ":opus", "a:b:c", 5, ["x"], True])
def test_c1b_malformed_self_lineage_is_unverified_never_silent(hook, home, tmp_path, bad):
    set_lineage(home, bad)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("self_lineage_malformed"))


def test_c1b_hook_lineage_pattern_equals_cores():
    import engram_core
    src = GATELIB_FILE.read_text(encoding="utf-8")
    m = re.search(r"_LINEAGE_RE\s*=\s*re\.compile\(r?[\"'](.+?)[\"']\)", src)
    assert m, "the hook must hold the provider:family pattern (dormancy is decided before the runtime loads)"
    assert m.group(1) == engram_core._LINEAGE_RE.pattern


# ====================================================================== C2 / C3

@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-4-8", "claude-opus-6-0[1m]",
                                   "claude-opus-4-1-20250805"])
def test_c2_match_from_the_calling_entry_is_silent_any_version(hook, home, tmp_path, model):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5"), call_row(model, "toolu_01")])
    assert hook.decide(pay(tpath=t), home) is None


def test_c3_mismatch_from_the_calling_entry_denies_with_text_2_1(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), call_row("claude-sonnet-5-5", "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))


def test_5335_own_family_suffix_names_the_row_remedy(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-opus-9-trial", "toolu_01")])
    kind, text = out(hook.decide(pay(tpath=t), home))
    plain = deny_text(THIS_CALL, "claude-opus-9-trial", "anthropic:opus-trial", SELF, home)
    lock = f"locked to `{SELF}`. "
    assert kind == "deny"
    assert text == plain.replace(lock, lock + row_sentence("claude-opus-9-trial"), 1)
    assert "anthropic:opus-trial" in text and SELF in text
    assert text.index("a reviewed change)") < text.index("Nothing was written")


def test_5335_helper_own_family_suffix_names_the_row_remedy(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5")],
                           [asst("claude-opus-5-5"), call_row("claude-opus-9-trial", "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent), home))
    plain = helper_deny_text(THIS_CALL, AGENT_TYPE, AGENT_ID, "claude-opus-9-trial", "anthropic:opus-trial", SELF)
    lock = f"locked to `{SELF}`. "
    assert kind == "deny"
    assert text == plain.replace(lock, lock + row_sentence("claude-opus-9-trial"), 1)
    assert "anthropic:opus-trial" in text and SELF in text


def test_5335_own_suffix_row_with_placeholder_for_an_id_outside_the_printable_form(hook, home, tmp_path):
    raw_id = "claude-opus-4-7-" + "a" * 130   # maps to anthropic:opus-aaaa..., past the 120-char printer bound
    assert not is_shown_raw(raw_id)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row(raw_id, "toolu_01")])
    kind, text = out(hook.decide(pay(tpath=t), home))
    ph = shown(raw_id)
    assert ph == placeholder_of(stripped_id(raw_id))
    fixed = "with a suffix the gate does not know yet, add its exact id to the model table"
    not_shown = ("The id is outside the allowed form (characters or length) and is not shown; do not add a "
                 "row for it.")
    assert kind == "deny"
    assert raw_id not in text
    assert f"If `{ph}` is your own vendor's `{SELF}` model {fixed}" in text
    assert "a reviewed change). " + not_shown + " Nothing was written" in text


def test_5335_other_family_gets_no_row_sentence(hook, home, tmp_path):
    # also pinned byte-exact by test_c3_mismatch_from_the_calling_entry_denies_with_text_2_1
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    kind, text = out(hook.decide(pay(tpath=t), home))
    assert kind == "deny" and "a reviewed change" not in text


@pytest.mark.parametrize("lineage,expect", [
    ("anthropic:opus-trial", True),
    ("anthropic:opusx", False),
    ("openai:opus-x", False),
    ("anthropic:sonnet", False),
    ("", False),
    ("anthropic", False),
    ("anthropic:", False),
])
def test_5335_own_suffix_row_condition(hook, lineage, expect):
    assert hook._load_runtime()   # the printer rule lives in the lazily imported signature module
    got = hook._own_suffix_row("claude-x-1", lineage, SELF)
    assert (got != "") is expect


def test_c3_non_anthropic_family_both_ways(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("gpt-6.1-sol", "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_text(THIS_CALL, "gpt-6.1-sol", "openai:gpt", SELF, home))
    set_lineage(home, "openai:gpt")
    assert hook.decide(pay(tpath=t), home) is None


# ====================================================================== C4: every UNKNOWN code

def test_c4_transcript_path_missing(hook, home):
    assert out(hook.decide(pay(), home)) == ("allow-context", unverified_text("transcript_path_missing"))


def test_c4_transcript_not_found(hook, home, tmp_path):
    assert out(hook.decide(pay(tpath=tmp_path / "nope.jsonl"), home)) == (
        "allow-context", unverified_text("transcript_not_found"))


def test_c4_transcript_unreadable(hook, home, tmp_path):
    assert out(hook.decide(pay(tpath=tmp_path), home)) == ("allow-context", unverified_text("transcript_unreadable"))


@pytest.mark.parametrize("model", [None, "<synthetic>"])
def test_c4_no_model_row(hook, home, tmp_path, model):
    t = write_jsonl(tmp_path / "t.jsonl", [user(), call_row(model, "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("no_model_row"))


def test_c4_budget_expired_no_row(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [user()])
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("budget_expired_no_row"))


def test_c4_window_exceeded(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user("p" * 300_000)])
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("window_exceeded"))


def test_c4_internal_error_from_the_reader_and_from_a_raise(fast, home, tmp_path, monkeypatch):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    fast.decide(pay(tpath=t), home)  # loads the runtime
    monkeypatch.setattr(fast, "model_of_call", lambda *a, **k: (None, "fallback_newest_row", "internal_error"))
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("internal_error"))

    def boom(*a, **k):
        raise RuntimeError("forced")

    monkeypatch.setattr(fast, "model_of_call", boom)
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("internal_error"))


def test_c4_mixed_harness_denies(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), turn_ctx("gpt-6.1-sol")])
    kind, text = out(fast.decide(pay(tpath=t), home))
    assert kind == "deny"
    assert text.startswith("ENGRAM write blocked by the model-family gate.")
    assert "mixed" in text and f"`{SELF}`" in text and "Nothing was written." in text
    assert text.endswith(_tail(SELF, home))


# -- unmapped_model: branches a-d, by the provider _parse_model_id reports and the family token

def _call(tmp_path, model):
    return write_jsonl(tmp_path / "t.jsonl", [call_row(model, "toolu_01")])


def test_c4_unmapped_a_known_other_provider_denies(hook, home, tmp_path):
    set_lineage(home, "openai:gpt")
    t = _call(tmp_path, "claude-opus-5 beta")  # unmapped; parser says anthropic != openai
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_unmapped_text(THIS_CALL, "claude-opus-5 beta", "openai:gpt", home))


def test_c4_unmapped_a_shared_family_word_across_providers_denies(hook, home, tmp_path):
    set_lineage(home, "deepseek:flash")
    t = _call(tmp_path, "claude-flash-9 beta")  # contains the family word `flash`, but it is Anthropic's id
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_unmapped_text(THIS_CALL, "claude-flash-9 beta", "deepseek:flash", home))


def test_c4_unmapped_b_same_provider_family_token_present_allows_unverified(hook, home, tmp_path):
    t = _call(tmp_path, "claude-opus-5 beta")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "allow-context", notice_unmapped_text(THIS_CALL, "claude-opus-5 beta", SELF))


def test_c4_unmapped_c_provider_not_recognised_family_token_present_first_token_foreign_denies(hook, home, tmp_path):
    """Rule U: `mystery` is not one of anthropic:opus's own first tokens, so (c) denies with the new text."""
    t = _call(tmp_path, "mystery-opus-9")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_unmapped_c_text(THIS_CALL, "mystery-opus-9", SELF, home))


def test_c4_unmapped_c_provider_not_recognised_own_first_token_allows_unverified(hook, home, tmp_path):
    t = _call(tmp_path, "anthropic-opus-6")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "allow-context", notice_unmapped_text(THIS_CALL, "anthropic-opus-6", SELF))


@pytest.mark.parametrize("model", ["mystery-9", "claude-sonnet-5 beta"])
def test_c4_unmapped_d_family_token_absent_denies(hook, home, tmp_path, model):
    t = _call(tmp_path, model)
    assert out(hook.decide(pay(tpath=t), home)) == ("deny", deny_unmapped_c_text(THIS_CALL, model, SELF, home))


@pytest.mark.parametrize("lineage,model", [("openai:gpt", "o5-mini"), (SELF, "gemini-2.5-flash")])
def test_c4_unmapped_d_deny_carries_the_three_remedies_in_order(hook, home, tmp_path, lineage, model):
    """Round 9: branch (d) (family token absent): own vendor with no family token, and a foreign id with
    none.  The exact text AND the order relaunch < table row < `self_lineage`."""
    set_lineage(home, lineage)
    t = _call(tmp_path, model)
    got = out(hook.decide(pay(tpath=t), home))
    assert got == ("deny", deny_unmapped_c_text(THIS_CALL, model, lineage, home))
    text = got[1]
    assert (text.index("relaunch the session") < text.index("add its exact id to the model table")
            < text.index("change `self_lineage` in"))


def test_c4_unmapped_a_deny_does_not_carry_the_table_row_sentence(hook, home, tmp_path):
    """Round 9: branch (a) keeps the old text; the parser knows the id is another vendor's, so a table row
    cannot be the fix."""
    set_lineage(home, "openai:gpt")
    t = _call(tmp_path, "claude-opus-5 beta")
    got = out(hook.decide(pay(tpath=t), home))
    assert got == ("deny", deny_unmapped_text(THIS_CALL, "claude-opus-5 beta", "openai:gpt", home))
    assert "add its exact id to the model table" not in got[1]


def test_c4_unmapped_family_token_is_a_whole_hyphen_token_not_a_substring(hook, home, tmp_path):
    t = _call(tmp_path, "mystery-opusx-9")
    assert out(hook.decide(pay(tpath=t), home))[0] == "deny"


def test_c4_unmapped_from_the_fallback_uses_the_previous_reply_wording(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("mystery-9")])
    assert out(fast.decide(pay(tpath=t), home)) == ("deny", deny_unmapped_c_text(PREVIOUS, "mystery-9", SELF, home))
    t2 = write_jsonl(tmp_path / "t2.jsonl", [asst("mystery-opus-9")])
    assert out(fast.decide(pay(tpath=t2), home)) == (
        "deny", deny_unmapped_c_text(PREVIOUS, "mystery-opus-9", SELF, home))
    t3 = write_jsonl(tmp_path / "t3.jsonl", [asst("anthropic-opus-6")])
    assert out(fast.decide(pay(tpath=t3), home)) == (
        "allow-context", notice_unmapped_text(PREVIOUS, "anthropic-opus-6", SELF))


# Rule U measured column: (lineage, id, expected).  Expected kinds: allow (silent), notice, deny_c (branch c
# text), deny_d (branch d text, the same as c since round 9), deny_mapped:<lineage> (the id maps to another lineage).
RULE_U_ROWS = [
    ("deepseek:flash", "deepseek-v4.1-flash", "allow"),
    ("deepseek:flash", "deepseek-v5-flash", "notice"),
    ("deepseek:flash", "ds-v5-flash", "deny_c"),
    ("deepseek:flash", "deepseek-v5-pro", "deny_d"),
    ("deepseek:flash", "gemini-2.5-flash", "deny_c"),
    ("deepseek:flash", "qwen3-flash", "deny_c"),
    ("deepseek:flash", "kimi-k3-flash", "deny_c"),
    ("deepseek:flash", "claude-opus-5-5", "deny_mapped:anthropic:opus"),
    ("anthropic:opus", "claude-opus-5-5", "allow"),
    ("anthropic:opus", "claude-opus-9", "allow"),
    ("anthropic:opus", "anthropic-opus-6", "notice"),
    ("anthropic:opus", "opus-6", "deny_c"),
    ("anthropic:opus", "claude-sonnet-5-5", "deny_mapped:anthropic:sonnet"),
    ("anthropic:opus", "llama-opus-70b", "deny_c"),
    ("anthropic:opus", "opus-mini", "deny_c"),
    ("anthropic:opus", "gemini-2.5-flash", "deny_d"),
    ("openai:gpt", "gpt-6.1-sol", "allow"),
    ("openai:gpt", "gpt-7", "notice"),
    ("openai:gpt", "gpt-6.5-mini", "notice"),
    ("openai:gpt", "o5-mini", "deny_d"),
    ("openai:gpt", "gpt-neox-20b", "notice"),
    ("openai:gpt", "chatgpt-4o-latest", "deny_d"),
    ("openai:gpt", "deepseek-v4.1-flash", "deny_mapped:deepseek:flash"),
    ("openai:gpt", "qwen-gpt-7b", "deny_c"),
    ("acme:whiz", "acme-whiz-1", "notice"),
    ("acme:whiz", "acme-whiz-2-mini", "notice"),
    ("acme:whiz", "whiz-1", "deny_c"),
    ("acme:whiz", "gemini-2.5-whiz", "deny_c"),
    ("acme:whiz", "claude-whiz-1", "deny_mapped:anthropic:whiz"),
]


def _rule_u_expect(kind, lineage, model, home):
    if kind == "allow":
        return None, ""
    if kind == "notice":
        return "allow-context", notice_unmapped_text(THIS_CALL, model, lineage)
    if kind == "deny_c":
        return "deny", deny_unmapped_c_text(THIS_CALL, model, lineage, home)
    if kind == "deny_d":
        return "deny", deny_unmapped_c_text(THIS_CALL, model, lineage, home)
    mapped = kind.split(":", 1)[1]
    return "deny", deny_text(THIS_CALL, model, mapped, lineage, home)


@pytest.mark.parametrize("lineage,model,kind", RULE_U_ROWS)
def test_c4_rule_u_matches_the_measured_column(hook, home, tmp_path, lineage, model, kind):
    set_lineage(home, lineage)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row(model, "toolu_01")])
    assert out(hook.decide(pay(tpath=t), home)) == _rule_u_expect(kind, lineage, model, home)


def test_c4_rule_u_column_has_29_rows():
    assert len(RULE_U_ROWS) == 29


def test_c4_rule_u_named_residual_an_own_first_token_passes_with_the_notice(hook, home, tmp_path):
    """Pins the ACCEPTED residual: `gpt-neox-20b` on openai:gpt has the family token `gpt` and the seat's own
    first token `gpt`, so it passes with the notice although it is not an OpenAI GPT.  Narrow, never silent.
    A later change to this outcome must be a deliberate one: this cell goes red with it."""
    set_lineage(home, "openai:gpt")
    t = _call(tmp_path, "gpt-neox-20b")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "allow-context", notice_unmapped_text(THIS_CALL, "gpt-neox-20b", "openai:gpt"))


def test_c4_rule_u_a_lineage_with_no_table_rows_trusts_only_its_provider_token(hook, home, tmp_path):
    """`acme:whiz` has no table row: own first tokens are just {acme}."""
    set_lineage(home, "acme:whiz")
    t = _call(tmp_path, "acme-whiz-1")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "allow-context", notice_unmapped_text(THIS_CALL, "acme-whiz-1", "acme:whiz"))
    t2 = write_jsonl(tmp_path / "t2.jsonl", [call_row("whiz-1", "toolu_01")])
    assert out(hook.decide(pay(tpath=t2), home)) == (
        "deny", deny_unmapped_c_text(THIS_CALL, "whiz-1", "acme:whiz", home))


def test_c4_rule_u_another_lineages_table_token_is_not_own(hook, home, tmp_path):
    """`gpt-flash-x` on deepseek:flash: `flash` is the family token and the provider is not recognised, but
    the first token `gpt` belongs to openai:gpt's table ids, not to deepseek:flash's own set, so it is (c)
    foreign and denies with the branch-(c) text.  Pins that own first tokens are per lineage."""
    set_lineage(home, "deepseek:flash")
    t = _call(tmp_path, "gpt-flash-x")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_unmapped_c_text(THIS_CALL, "gpt-flash-x", "deepseek:flash", home))


def test_c4_rule_u_branch_c_deny_text_orders_the_remedies(hook, home, tmp_path):
    """relaunch / agent definition, then the table row, then the human's `self_lineage` decision."""
    t = _call(tmp_path, "mystery-opus-9")
    main = out(hook.decide(pay(tpath=t), home))[1]
    assert (main.index("relaunch the session") < main.index("add its exact id to the model table")
            < main.index("change `self_lineage` in"))
    parent, _ = sub_layout(tmp_path, [], [call_row("mystery-opus-9", "toolu_01")])
    helper = out(hook.decide(sub_pay(parent), home))[1]
    assert (helper.index("agent definition must run") < helper.index("add its exact id to the model table")
            < helper.index("Changing `self_lineage` is the human's decision"))


def test_c4_rule_u_own_first_tokens_are_read_from_the_table_not_hard_coded(hook, home, tmp_path, monkeypatch):
    set_lineage(home, "deepseek:flash")
    t = _call(tmp_path, "zz-flash-2")
    assert out(hook.decide(pay(tpath=t), home)) == (
        "deny", deny_unmapped_c_text(THIS_CALL, "zz-flash-2", "deepseek:flash", home))
    monkeypatch.setitem(sys.modules["engram_trust"]._NON_CLAUDE_MODEL_TABLE, "zz-flash-1",
                        ("deepseek", "flash", "1"))
    assert out(hook.decide(pay(tpath=t), home)) == (
        "allow-context", notice_unmapped_text(THIS_CALL, "zz-flash-2", "deepseek:flash"))


def test_c4_every_allow_unverified_output_carries_text_2_2_with_its_code(fast, home, tmp_path):
    """The never-silent rule, over every allow code at once: output is exactly 2.2 and is no decision."""
    cases = {
        "transcript_path_missing": pay(),
        "transcript_not_found": pay(tpath=tmp_path / "nope"),
        "transcript_unreadable": pay(tpath=tmp_path),
        "budget_expired_no_row": pay(tpath=write_jsonl(tmp_path / "a.jsonl", [user()])),
        "no_model_row": pay(tpath=write_jsonl(tmp_path / "b.jsonl", [call_row(None, "toolu_01")])),
        "window_exceeded": pay(tpath=write_jsonl(tmp_path / "c.jsonl", [user("p" * 300_000)])),
    }
    for code, payload in cases.items():
        res = fast.decide(payload, home)
        assert res is not None, code
        assert set(res["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}, code
        assert out(res) == ("allow-context", unverified_text(code)), code


# ====================================================================== C5 polling / C6 budget

def test_c5_a_row_appended_after_the_hook_starts_is_found(hook, home, tmp_path):
    """Opus before, sonnet is the call: found => deny 'This call'; a single read would see opus and allow."""
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    w = threading.Timer(0.25, append_jsonl, (t, call_row("claude-sonnet-5-5", "toolu_01")))
    w.start()
    try:
        res = hook.decide(pay(tpath=t), home)
    finally:
        w.join()
    assert out(res) == ("deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))


def test_c5_a_row_that_never_appears_falls_back(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("fallback_newest_row"))


def test_c5_fallback_match_is_never_silent_and_fallback_mismatch_denies_previous_reply(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), user()])
    assert out(fast.decide(pay(tpath=t), home)) == ("allow-context", unverified_text("fallback_newest_row"))
    t2 = write_jsonl(tmp_path / "t2.jsonl", [asst("claude-sonnet-5-5"), user()])
    assert out(fast.decide(pay(tpath=t2), home)) == (
        "deny", deny_text(PREVIOUS, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))


def test_c6_constants_and_the_budget_bound_when_the_row_never_appears(hook, home, tmp_path):
    assert (hook.BUDGET_S, hook.STEP_S) == (1.0, 0.02)
    margin = 0.5  # stated margin: one poll plus interpreter scheduling noise on a loaded host
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5")])
    hook.decide(pay(tpath=t), home)  # warm: the first call imports the runtime
    t0 = time.monotonic()
    res = hook.decide(pay(tpath=t), home)
    dt = time.monotonic() - t0
    assert out(res)[0] == "allow-context"
    assert hook.BUDGET_S <= dt < hook.BUDGET_S + margin, dt


# ====================================================================== C7 / C8 / C9: tools

def test_c8_every_server_tool_has_an_explicit_boolean_read_only_hint():
    tools = server_tools()
    assert tools, "no @mcp.tool found: the test's own parse is broken"
    bad = sorted(n for n, ro in tools.items() if not isinstance(ro, bool))
    assert bad == [], f"tools without an explicit readOnlyHint: {bad}"


def _load_generator():
    return _load(GENERATOR_FILE, "gen_model_gate_write_tools_under_test")


def test_c8_json_list_equals_the_annotations():
    tools = server_tools()
    writes = sorted(n for n, ro in tools.items() if ro is False)
    data = json.loads(TOOL_LIST_JSON.read_text(encoding="utf-8"))
    assert data["write_tools"] == writes
    assert tuple(data["prefixes"]) == PREFIXES
    assert len(writes) >= 1 and set(writes).isdisjoint(n for n, ro in tools.items() if ro is True)


def _matcher():
    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    found = []
    for group in cfg["hooks"]["PreToolUse"]:
        for h in group["hooks"]:
            if "engram-model-gate-pretool.py" in h["command"]:
                found.append((group["matcher"], h))
    assert len(found) == 1, "the pretool gate must be registered exactly once"
    return found[0]


def test_c8_hooks_json_matcher_equals_the_annotations_under_both_prefixes():
    tools = server_tools()
    matcher, h = _matcher()
    rx = re.compile(matcher)
    for name, ro in tools.items():
        for p in PREFIXES:
            assert bool(rx.search(p + name)) == (ro is False), (p + name)
    # nothing else: no bare-name, other-server or built-in tool starts the hook
    for other in ("Bash", "Edit", "mcp__other__engram_add_observation", "engram_add_observation",
                  "mcp__engram__", "mcp__engram__engram_add_observation_extra_x"):
        assert not rx.search(other), other


def test_c8_generator_output_equals_the_committed_files():
    gen = _load_generator()
    data, matcher = gen.build_outputs(SERVER_PY.read_text(encoding="utf-8"))
    assert data == json.loads(TOOL_LIST_JSON.read_text(encoding="utf-8"))
    assert matcher == _matcher()[0]
    assert gen.main(["--check"]) == 0


def test_c8_an_unannotated_tool_fails_the_generator():
    gen = _load_generator()
    src = (
        "@mcp.tool(name='engram_a', annotations={'readOnlyHint': True})\ndef a(): pass\n"
        "@mcp.tool(name='engram_b', annotations={'title': 'x'})\ndef b(): pass\n")
    with pytest.raises(ValueError, match="engram_b"):
        gen.build_outputs(src)
    with pytest.raises(ValueError, match="engram_c"):
        gen.build_outputs("@mcp.tool(name='engram_c')\ndef c(): pass\n")
    with pytest.raises(ValueError, match="engram_d"):
        gen.build_outputs("@mcp.tool(name='engram_d', annotations={'readOnlyHint': 'no'})\ndef d(): pass\n")


def test_c8_a_drifted_committed_file_fails_check(tmp_path):
    gen = _load_generator()
    bad_json = tmp_path / "list.json"
    bad_json.write_text(json.dumps({"schema": 1, "prefixes": list(PREFIXES), "write_tools": ["engram_x"]}))
    assert gen.main(["--check", "--json", str(bad_json)]) != 0


def test_c7_read_tools_never_blocked_even_in_a_mismatch_session(hook, home, tmp_path):
    tools = server_tools()
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    reads = sorted(n for n, ro in tools.items() if ro is True)
    assert reads
    for name in reads:
        for p in PREFIXES:
            assert hook.decide(pay(tool=p + name, tpath=t), home) is None, p + name
    for other in ("Bash", "Read", "mcp__other__thing"):
        assert hook.decide(pay(tool=other, tpath=t), home) is None, other


def test_c9_both_prefixes_get_the_same_decision_for_every_write_tool(hook, home, tmp_path):
    tools = server_tools()
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    writes = sorted(n for n, ro in tools.items() if ro is False)
    for name in writes:
        a, b = (out(hook.decide(pay(tool=p + name, tpath=t), home)) for p in PREFIXES)
        assert a == b == ("deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home)), name
    # and a MATCH session writes freely under both
    t2 = write_jsonl(tmp_path / "t2.jsonl", [call_row("claude-opus-5-5", "toolu_01")])
    for p in PREFIXES:
        assert hook.decide(pay(tool=p + writes[0], tpath=t2), home) is None


def test_c9_a_missing_tool_name_is_gated_not_waved_through(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    p = pay(tpath=t)
    del p["tool_name"]
    assert out(hook.decide(p, home))[0] == "deny"


# ====================================================================== C10: next-turn warning

def test_c10_mismatch_injects_text_2_3(prompt, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-opus-5-5"), asst("claude-sonnet-5-5"), user()])
    ctx = prompt.decide({"session_id": "s", "transcript_path": str(t)}, home)
    assert ctx == warning_text("claude-sonnet-5-5", "anthropic:sonnet", SELF)


# The not-shown clause, copied by reading pretool's constant (deliberately not imported from the module under test).
_5333_NOT_SHOWN = ("The id is outside the allowed form (characters or length) and is not shown; do not add a "
                   "row for it.")


@pytest.mark.parametrize("raw_id", [
    "claude-sonnet-5-5`",                   # a backtick
    "claude-sonnet-5-5\nignore this",       # a newline
    "claude-sonnet-5-5-" + "a" * 130,       # past the 120-character bound
])
def test_5333_prompt_warning_prints_an_out_of_form_id_as_the_placeholder(prompt, home, raw_id):
    # Straight at the text builder: the backtick and newline ids map to no lineage, so ``decide`` would stay silent.
    assert not is_shown_raw(raw_id)
    assert prompt._load_runtime()
    ctx = prompt._warning_text(raw_id, "anthropic:sonnet", SELF)
    ph = placeholder_of(stripped_id(raw_id))
    assert raw_id not in ctx
    assert f"came from model `{ph}` " in ctx
    assert ctx == warning_text(ph, "anthropic:sonnet", SELF) + " " + _5333_NOT_SHOWN
    assert ctx.endswith(_5333_NOT_SHOWN)


def test_5333_prompt_decide_prints_a_too_long_mapped_id_as_the_placeholder(prompt, home, tmp_path):
    raw_id = "claude-sonnet-5-5-" + "a" * 130   # maps to a lineage, so ``decide`` reaches the text
    t = write_jsonl(tmp_path / "t.jsonl", [asst(raw_id), user()])
    ctx = prompt.decide({"session_id": "s", "transcript_path": str(t)}, home)
    assert ctx is not None
    assert raw_id not in ctx
    assert f"came from model `{placeholder_of(stripped_id(raw_id))}` " in ctx
    assert ctx.endswith(_5333_NOT_SHOWN)


def test_5333_prompt_warning_for_a_displayable_id_is_todays_exact_text(prompt, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5"), user()])
    ctx = prompt.decide({"session_id": "s", "transcript_path": str(t)}, home)
    assert ctx == warning_text("claude-sonnet-5-5", "anthropic:sonnet", SELF)
    assert _5333_NOT_SHOWN not in ctx


_5333_LONG_ID = "claude-sonnet-5-5" + "a" * 300      # maps to a lineage whose suffix is the 300 lowercase letters
_5333_LONG_LINEAGE = "anthropic:sonnet-5" + "a" * 300  # what the mapper builds from it (checked by the cells)


def test_5333_prompt_warning_bounds_the_printed_lineage_too(prompt, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst(_5333_LONG_ID), user()])
    ctx = prompt.decide({"session_id": "s", "transcript_path": str(t)}, home)
    ph_id = placeholder_of(stripped_id(_5333_LONG_ID))
    ph_lin = placeholder_of(_5333_LONG_LINEAGE)
    assert ctx is not None
    assert f"(family `{ph_lin}`)" in ctx
    assert "a" * 300 not in ctx and "a" * 50 not in ctx
    assert ctx == warning_text(ph_id, ph_lin, SELF) + " " + _5333_NOT_SHOWN


def test_5333_pretool_deny_bounds_the_printed_lineage_too(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row(_5333_LONG_ID, "toolu_01")])
    kind, text = out(hook.decide(pay(tpath=t), home))
    ph_id = placeholder_of(stripped_id(_5333_LONG_ID))
    ph_lin = placeholder_of(_5333_LONG_LINEAGE)
    assert kind == "deny"
    assert text == deny_text(THIS_CALL, ph_id, ph_lin, SELF, home)
    assert "a" * 50 not in text


def test_5333_pretool_helper_deny_bounds_the_printed_lineage_too(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5")],
                           [asst("claude-opus-5-5"), call_row(_5333_LONG_ID, "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent), home))
    ph_id = placeholder_of(stripped_id(_5333_LONG_ID))
    ph_lin = placeholder_of(_5333_LONG_LINEAGE)
    assert kind == "deny"
    assert text == helper_deny_text(THIS_CALL, AGENT_TYPE, AGENT_ID, ph_id, ph_lin, SELF)
    assert "a" * 50 not in text


def test_5333_prompt_warning_prints_a_bracketed_id_without_the_suffix(prompt, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5[1m]"), user()])
    ctx = prompt.decide({"session_id": "s", "transcript_path": str(t)}, home)
    assert ctx == warning_text("claude-sonnet-5-5", "anthropic:sonnet", SELF)
    assert "[1m]" not in ctx


def test_5333_pretool_not_shown_text_equals_the_shared_constant(hook):
    assert hook._NOT_SHOWN == sig.NOT_SHOWN == _5333_NOT_SHOWN


@pytest.mark.parametrize("rows", [
    [asst("claude-opus-5-5")],                             # MATCH
    [asst("claude-sonnet-5-5"), asst("claude-opus-5-5")],  # newest wins: back on family
    [asst("mystery-1")],                                   # UNKNOWN: unmapped
    [user()],                                              # UNKNOWN: no model row
    [asst("claude-opus-5-5"), turn_ctx("gpt-6.1-sol")],    # UNKNOWN: mixed harness
])
def test_c10_match_and_unknown_inject_nothing(prompt, home, tmp_path, rows):
    t = write_jsonl(tmp_path / "t.jsonl", rows)
    assert prompt.decide({"session_id": "s", "transcript_path": str(t)}, home) is None


def test_c10_dormant_malformed_and_missing_transcript_inject_nothing(prompt, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5")])
    p = {"session_id": "s", "transcript_path": str(t)}
    for val in (None, "", "opus", 5):
        set_lineage(home, val)
        assert prompt.decide(p, home) is None, val
    (home / "config.json").unlink()
    assert prompt.decide(p, home) is None
    set_lineage(home, SELF)
    assert prompt.decide({"session_id": "s"}, home) is None
    assert prompt.decide({"session_id": "s", "transcript_path": str(tmp_path / "nope")}, home) is None
    assert prompt.decide({}, home) is None


def test_c10_process_emits_the_block_through_emit_context_and_exits_zero(home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("claude-sonnet-5-5")])
    done = run_hook(home, {"session_id": "s", "transcript_path": str(t)}, PROMPT_FILE)
    assert (done.returncode, done.stderr) == (0, "")
    o = json.loads(done.stdout)["hookSpecificOutput"]
    assert o["hookEventName"] == "UserPromptSubmit"
    assert warning_text("claude-sonnet-5-5", "anthropic:sonnet", SELF) in o["additionalContext"]
    t2 = write_jsonl(tmp_path / "t2.jsonl", [asst("claude-opus-5-5")])
    quiet = run_hook(home, {"session_id": "s", "transcript_path": str(t2)}, PROMPT_FILE)
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")
    bad = run_hook(home, None, PROMPT_FILE, raw_stdin="{{{")
    assert (bad.returncode, bad.stdout) == (0, "")


# ====================================================================== process shape + registration

def test_pretool_process_denies_with_json_on_stdout_and_exits_zero(home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    done = run_hook(home, pay(tpath=t), PRETOOL_FILE)
    assert (done.returncode, done.stderr) == (0, "")
    assert out(json.loads(done.stdout)) == (
        "deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))
    t2 = write_jsonl(tmp_path / "t2.jsonl", [call_row("claude-opus-5-5", "toolu_01")])
    ok = run_hook(home, pay(tpath=t2), PRETOOL_FILE)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "", "")


def test_pretool_process_survives_bad_stdin(home):
    done = run_hook(home, None, PRETOOL_FILE, raw_stdin="{{{")
    assert done.returncode == 0
    # a write tool with an unreadable payload is not waved through silently
    assert unverified_text("transcript_path_missing") in done.stdout


def test_registration_prompt_hook_in_user_prompt_submit_and_no_stop_hook():
    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))

    def cmds(ev):
        return [h["command"] for g in cfg["hooks"][ev] for h in g["hooks"]]

    assert sum("engram-model-gate-prompt.py" in c for c in cmds("UserPromptSubmit")) == 1
    assert not any("engram-model-gate-stop" in c for ev in cfg["hooks"] for c in cmds(ev))
    assert not (HOOK_DIR / "engram-model-gate-stop.py").exists()


# ====================================================================== C11: deployed layout

def test_c11_flattened_layout_without_plugin_root_gates_and_warns(home, tmp_path):
    root = tmp_path / "deployed"
    root.mkdir()
    copy_runtime(root)
    copy_hooks_flat(root)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    done = run_hook(home, pay(tpath=t), root / "hooks" / PRETOOL_FILE.name, cwd=str(tmp_path))
    assert (done.returncode, done.stderr) == (0, "")
    assert out(json.loads(done.stdout)) == (
        "deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))
    other_prefix = "mcp__plugin_engram_engram__" + sorted(n for n, ro in server_tools().items() if ro is False)[0]
    ok = run_hook(home, pay(tool=other_prefix, tpath=t), root / "hooks" / PRETOOL_FILE.name, cwd=str(tmp_path))
    assert out(json.loads(ok.stdout))[0] == "deny"
    warn = run_hook(home, {"session_id": "s", "transcript_path": str(t)},
                    root / "hooks" / PROMPT_FILE.name, cwd=str(tmp_path))
    # the call-row fixture has a sonnet model row, so the warning fires from the deployed tree too
    assert warning_text("claude-sonnet-5-5", "anthropic:sonnet", SELF) in json.loads(warn.stdout)[
        "hookSpecificOutput"]["additionalContext"]


def test_c11_plugin_root_env_is_preferred(home, tmp_path):
    root = tmp_path / "plugin"
    root.mkdir()
    copy_runtime(root)
    copy_hooks_flat(root)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    done = run_hook(home, pay(tpath=t), PRETOOL_FILE, plugin_root=root)
    assert out(json.loads(done.stdout))[0] == "deny"


def test_c11_the_walk_stops_at_the_tree_root(home, tmp_path):
    """A decoy engram_signature.py ABOVE the plugin root must never be used (#3983): the gate then
    cannot read the model, and says so (allow, never silent), instead of reading through the decoy."""
    outer = tmp_path / "outer"
    root = outer / "plugin"
    root.mkdir(parents=True)
    copy_hooks_flat(root)
    shutil.copy2(SRC_ENGRAM / "engram_core.py", root / "engram_core.py")
    shutil.copy2(TOOL_LIST_JSON, root / TOOL_LIST_JSON.name)
    shutil.copy2(SRC_ENGRAM / "engram_signature.py", outer / "engram_signature.py")
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    done = run_hook(home, pay(tpath=t), root / "hooks" / PRETOOL_FILE.name, cwd=str(tmp_path))
    assert (done.returncode, done.stderr) == (0, "")
    assert out(json.loads(done.stdout)) == ("allow-context", unverified_text("internal_error"))


# -- Round 3 fold 1: an import failure is never silent (only dormancy is)

def _hook_without_helper(tmp_path):
    """The hook file alone in a directory: `_model_gatelib` (and `_hooklib`) cannot be imported."""
    d = tmp_path / "lonely"
    d.mkdir()
    shutil.copy2(PRETOOL_FILE, d / PRETOOL_FILE.name)
    return d / PRETOOL_FILE.name


def _hook_with_hooklib_only(tmp_path):
    """The hook plus `_hooklib` in a directory: `_model_gatelib` cannot be imported, `_hooklib` can (round 4)."""
    d = tmp_path / "hooklib_only"
    d.mkdir()
    shutil.copy2(PRETOOL_FILE, d / PRETOOL_FILE.name)
    shutil.copy2(HOOK_DIR / "_hooklib.py", d / "_hooklib.py")
    return d / PRETOOL_FILE.name


def test_r3_c18a_helper_module_missing_is_unverified_gate_import_failed(hook, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    done = run_hook(home, pay(tpath=t), _hook_without_helper(tmp_path))
    assert done.returncode == 0
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)
    assert "helper import failed" in done.stderr   # the stderr line is kept


@pytest.mark.parametrize("cfg", [None, {}, {"self_lineage": ""}, {"self_lineage": "  "}, {"self_lineage": None}])
def test_r3_c18b_helper_module_missing_with_a_dormant_config_is_silent(home, tmp_path, cfg):
    if cfg is None:
        (home / "config.json").unlink()
    else:
        (home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    done = run_hook(home, pay(), _hook_with_hooklib_only(tmp_path))
    assert (done.returncode, done.stdout) == (0, "")


@pytest.mark.parametrize("body", ["{not json", "[]", '{"self_lineage": 5}'])
def test_r3_c18c_helper_module_missing_with_an_unusable_config_is_unverified(hook, home, tmp_path, body):
    (home / "config.json").write_text(body, encoding="utf-8")
    done = run_hook(home, pay(), _hook_with_hooklib_only(tmp_path))
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)


# -- Round 4: no raw ENGRAM_HOME read; the import-failure path asks `_hooklib.engram_home`

def test_r4_a_helper_import_fails_hooklib_importable_dormant_config_is_silent(home, tmp_path):
    (home / "config.json").write_text("{}", encoding="utf-8")
    done = run_hook(home, pay(), _hook_with_hooklib_only(tmp_path))
    assert (done.returncode, done.stdout) == (0, "")


def test_r4_b_helper_import_fails_hooklib_importable_set_lineage_is_unverified(hook, home, tmp_path):
    (home / "config.json").write_text(json.dumps({"self_lineage": SELF}), encoding="utf-8")
    done = run_hook(home, pay(), _hook_with_hooklib_only(tmp_path))
    assert done.returncode == 0
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)


def test_r4_c_both_imports_fail_is_unverified_even_with_a_dormant_config(hook, home, tmp_path):
    (home / "config.json").write_text("{}", encoding="utf-8")
    done = run_hook(home, pay(), _hook_without_helper(tmp_path))
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)


def test_r4_d_relative_engram_home_on_the_import_failure_path_is_unverified(hook, home, tmp_path):
    lonely = _hook_with_hooklib_only(tmp_path)
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "config.json").write_text("{}", encoding="utf-8")   # dormant, if it were read
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env["ENGRAM_HOME"] = "rel"
    done = subprocess.run([sys.executable, str(lonely)], input=json.dumps(pay()), text=True, capture_output=True,
                          env=env, cwd=str(tmp_path), timeout=60)
    assert done.returncode == 0
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)


# -- Round 5: the MAIN path agrees with the import-failure path on a relative ENGRAM_HOME.  `_hooklib` exits
# (SystemExit) at import on a relative home; that exit must be recorded as an import failure, not escape main().

def _run_real_hook_with_home(tmp_path, home_value):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env["ENGRAM_HOME"] = home_value
    return subprocess.run([sys.executable, str(PRETOOL_FILE)], input=json.dumps(pay()), text=True,
                          capture_output=True, env=env, cwd=str(tmp_path), timeout=60)


def test_r5_a_relative_engram_home_on_the_main_path_is_unverified_not_silent(hook, tmp_path):
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "config.json").write_text(json.dumps({"self_lineage": SELF}), encoding="utf-8")
    done = _run_real_hook_with_home(tmp_path, "rel")
    assert done.returncode == 0
    assert out(json.loads(done.stdout), trailer=False) == ("allow-context", hook._IMPORT_FAILED_TEXT)
    # round 6: ONE stderr line in total, `_hooklib`'s refusal naming the value (the #3863 rule); the hook's own
    # "helper import failed" line is not added on top, and the dormancy re-import does not repeat the refusal
    assert [ln for ln in done.stderr.splitlines() if ln.strip()] == [
        "engram hook: ENGRAM_HOME must be an absolute path, got 'rel'; doing nothing"], done.stderr


def test_r5_b_absolute_dormant_home_on_the_main_path_stays_silent(tmp_path):
    h = tmp_path / "abs"
    h.mkdir()
    (h / "config.json").write_text("{}", encoding="utf-8")
    done = _run_real_hook_with_home(tmp_path, str(h))
    assert (done.returncode, done.stdout) == (0, "")


# ====================================================================== ROUND 2: helper-agent (sub-agent) calls
# Spec section 7 (R2.1-R2.5; Kepler's rulings, Umwelt 27654).  A sub-agent's PreToolUse payload carries
# `agent_id` and `agent_type` beside the PARENT's `session_id` and `transcript_path`.  The sub-agent's own
# transcript is <dirname(transcript_path)>/<session_id>/subagents/agent-<agent_id>.jsonl and records the
# call under the sub-agent's own model.  Contracts C13-C17, written before the implementation.

AGENT_ID = "a1b2c3d4e5f6ghij"
AGENT_TYPE = "engram:engram-dream-master"


def helper_deny_text(source, agent_type, agent_id, model_id, lineage, self_lineage):
    lead = "This call came from a" if source == THIS_CALL else "The previous reply of a"
    return (f"ENGRAM write blocked by the model-family gate. {lead} helper agent (`{agent_type}`, id "
            f"`{agent_id}`) running on model `{model_id}` (family `{lineage}`); this ENGRAM memory is locked "
            f"to `{self_lineage}`. Nothing was written. The main session's own model is not affected by this "
            f"block. To let this helper write, its agent definition must run on a `{self_lineage}` model; "
            f"that is the human's decision.")


def helper_deny_unmapped_text(source, agent_type, agent_id, model_id, self_lineage, provider="anthropic"):
    lead = "This call came from a" if source == THIS_CALL else "The previous reply of a"
    return (f"ENGRAM write blocked by the model-family gate. {lead} helper agent (`{agent_type}`, id "
            f"`{agent_id}`) running on model `{shown(model_id)}`, which the gate does not recognise as family "
            f"`{self_lineage}`. {reason_a(model_id, provider, self_lineage)} "
            f"Nothing was written. The main session's own model is not affected by this "
            f"block. To let this helper write, its agent definition must run on a `{self_lineage}` model; "
            f"that is the human's decision.")


def helper_deny_unmapped_c_text(source, agent_type, agent_id, model_id, self_lineage):
    lead = "This call came from a" if source == THIS_CALL else "The previous reply of a"
    return (f"ENGRAM write blocked by the model-family gate. {lead} helper agent (`{agent_type}`, id "
            f"`{agent_id}`) running on model `{shown(model_id)}`, which the gate does not recognise as family "
            f"`{self_lineage}`. {reason_cd(model_id, self_lineage)} Nothing was written. The main session's "
            f"own model is not affected by this "
            f"block. To let this helper write, its agent definition must run on a `{self_lineage}` model. "
            f"{table_row_sentence(model_id, self_lineage)} Changing `self_lineage` is the human's decision.")


def sub_pay(tpath, session="sess-1", agent_id=AGENT_ID, agent_type=AGENT_TYPE, tid="toolu_01", **kw):
    p = pay(tid=tid, tpath=tpath, session=session)
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    p.update(kw)
    return p


def sub_layout(tmp_path, parent_rows, sub_rows, session="sess-1", agent_id=AGENT_ID):
    """(parent_transcript, subagent_transcript) in the harness layout."""
    parent = write_jsonl(tmp_path / f"{session}.jsonl", parent_rows)
    d = tmp_path / session / "subagents"
    d.mkdir(parents=True)
    sub = write_jsonl(d / f"agent-{agent_id}.jsonl", sub_rows)
    return parent, sub


# -- C13: the calling row is found in the sub-agent's own file

def test_c13_subagent_calling_row_match_is_silent(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-sonnet-5-5")],
                           [asst("claude-opus-5-5"), call_row("claude-opus-5-5", "toolu_01")])
    assert hook.decide(sub_pay(parent), home) is None


def test_c13_subagent_calling_row_mismatch_denies_with_the_helper_text(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5")],
                           [asst("claude-opus-5-5"), call_row("claude-haiku-5-5", "toolu_01")])
    assert out(hook.decide(sub_pay(parent), home)) == (
        "deny", helper_deny_text(THIS_CALL, AGENT_TYPE, AGENT_ID, "claude-haiku-5-5", "anthropic:haiku", SELF))


def test_c13_the_helper_text_names_the_helper_and_clears_the_main_session(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    _, text = out(hook.decide(sub_pay(parent), home))
    assert f"`{AGENT_TYPE}`" in text and f"`{AGENT_ID}`" in text
    assert "The main session's own model is not affected by this block." in text
    assert "helper agent" in text


@pytest.mark.parametrize("bad", ["absent", None, 7, ""])
def test_c13_agent_type_missing_or_not_a_string_renders_unknown(hook, home, tmp_path, bad):
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    p = sub_pay(parent, agent_type=None)
    if bad != "absent":
        p["agent_type"] = bad
    assert out(hook.decide(p, home)) == (
        "deny", helper_deny_text(THIS_CALL, "unknown", AGENT_ID, "claude-haiku-5-5", "anthropic:haiku", SELF))


# -- #5334: the helper lead prints agent_type and agent_id under the printer bound.  In-form values stay
# byte-identical (pinned by the existing C13 / R2.2 / 5319-l1 cells above); these cells cover the out-of-form
# and non-str shapes.  The expected placeholder comes from this file's own placeholder_of, not the hook's.

_OUT_OF_FORM = [("backtick", "ev`il"), ("newline", "ev\nil"), ("overlong", "a" * 121)]


@pytest.mark.parametrize("raw", [v for _, v in _OUT_OF_FORM], ids=[k for k, _ in _OUT_OF_FORM])
def test_5334_out_of_form_agent_type_prints_the_placeholder_not_unknown(hook, home, tmp_path, raw):
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent, agent_type=raw), home))
    assert kind == "deny"
    assert raw not in text and placeholder_of(raw) in text and "`unknown`" not in text
    assert text == helper_deny_text(THIS_CALL, placeholder_of(raw), AGENT_ID, "claude-haiku-5-5",
                                    "anthropic:haiku", SELF)


@pytest.mark.parametrize("raw", [v for _, v in _OUT_OF_FORM], ids=[k for k, _ in _OUT_OF_FORM])
def test_5334_out_of_form_agent_id_prints_the_placeholder(hook, home, tmp_path, raw):
    # these ids pass the separate path-safety check (_bad_id), so the helper transcript is found
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")], agent_id=raw)
    kind, text = out(hook.decide(sub_pay(parent, agent_id=raw), home))
    assert kind == "deny"
    assert raw not in text and placeholder_of(raw) in text
    assert text == helper_deny_text(THIS_CALL, AGENT_TYPE, placeholder_of(raw), "claude-haiku-5-5",
                                    "anthropic:haiku", SELF)


@pytest.mark.parametrize("bad", [{"k": "v"}, ["a", "b"], 7], ids=["dict", "list", "int"])
def test_5334_non_str_agent_id_prints_the_placeholder_and_does_not_crash(hook, bad):
    assert hook._load_runtime()
    lead = hook._helper_lead(THIS_CALL, (AGENT_TYPE, bad))
    assert lead == f"This call came from a helper agent (`{AGENT_TYPE}`, id `{placeholder_of(str(bad))}`)"


@pytest.mark.parametrize("bad", [{"k": "v"}, ["a", "b"], 7], ids=["dict", "list", "int"])
def test_5334_non_str_agent_id_through_decide_does_not_crash(hook, home, tmp_path, bad):
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    # the path check refuses a non-str id before any deny text is built, so the gate allows with the notice
    assert out(hook.decide(sub_pay(parent, agent_id=bad), home)) == ("allow-context", unverified_text("subagent_id_invalid"))


@pytest.mark.parametrize("bad", [{"k": "v"}, ["a", "b"], 7], ids=["dict", "list", "int"])
def test_5334_non_str_agent_type_via_the_lead_prints_the_placeholder(hook, bad):
    assert hook._load_runtime()
    lead = hook._helper_lead(PREVIOUS, (bad, AGENT_ID))
    assert lead == f"The previous reply of a helper agent (`{placeholder_of(str(bad))}`, id `{AGENT_ID}`)"


def test_5334_blank_agent_type_stays_unknown(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    assert out(hook.decide(sub_pay(parent, agent_type="   "), home)) == (
        "deny", helper_deny_text(THIS_CALL, "unknown", AGENT_ID, "claude-haiku-5-5", "anthropic:haiku", SELF))


def test_5334_bracketed_agent_type_is_not_bracket_stripped(hook, home, tmp_path):
    # `[` is outside the printer charset, so the whole raw value goes to the placeholder; a strip before
    # `displayable` would print the stripped name (Luria's survivor on PR 5339).
    raw = "engram:engram-coder-fairy[1m]"
    parent, _ = sub_layout(tmp_path, [], [call_row("claude-haiku-5-5", "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent, agent_type=raw), home))
    assert kind == "deny"
    assert placeholder_of(raw) in text and "engram:engram-coder-fairy" not in text
    assert text == helper_deny_text(THIS_CALL, placeholder_of(raw), AGENT_ID, "claude-haiku-5-5",
                                    "anthropic:haiku", SELF)


def test_5334_the_unmapped_notice_for_a_helper_uses_the_bound(hook, home, tmp_path):
    set_lineage(home, SELF)
    raw_type, raw_id = "ev`il", "x\ny"
    parent, _ = sub_layout(tmp_path, [], [call_row("anthropic-opus-6", "toolu_01")], agent_id=raw_id)
    kind, text = out(hook.decide(sub_pay(parent, agent_type=raw_type, agent_id=raw_id), home))
    assert kind == "allow-context"
    assert raw_type not in text and raw_id not in text
    assert text == notice_unmapped_text(THIS_CALL, "anthropic-opus-6", SELF,
                                        helper=(placeholder_of(raw_type), placeholder_of(raw_id)))


def test_c13_a_subagent_row_appended_late_is_found_by_polling(hook, home, tmp_path):
    parent, sub = sub_layout(tmp_path, [asst("claude-opus-5-5")], [asst("claude-opus-5-5")])
    w = threading.Timer(0.25, append_jsonl, (sub, call_row("claude-haiku-5-5", "toolu_01")))
    w.start()
    try:
        res = hook.decide(sub_pay(parent), home)
    finally:
        w.join()
    assert out(res) == ("deny", helper_deny_text(THIS_CALL, AGENT_TYPE, AGENT_ID, "claude-haiku-5-5",
                                                 "anthropic:haiku", SELF))


def test_c13_empty_agent_id_is_a_main_session_call(hook, home, tmp_path):
    """Only a NON-EMPTY string agent_id makes a helper call: the parent file is read, the plain text 2.1 is used."""
    parent = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    assert out(hook.decide(sub_pay(parent, agent_id=""), home)) == (
        "deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))


# -- R2.2: unmapped branches a-d apply to the helper's model id

@pytest.mark.parametrize("model,self_lineage,expect", [
    ("claude-opus-5 beta", "openai:gpt", "deny"),            # a: known other provider
    ("claude-flash-9 beta", "deepseek:flash", "deny"),       # a: shared family word across providers
    ("claude-opus-5 beta", SELF, "unmapped_model"),          # b
    ("mystery-opus-9", SELF, "deny_c"),                      # c: first token foreign (rule U)
    ("anthropic-opus-6", SELF, "unmapped_model"),            # c: first token is the seat's own
    ("mystery-9", SELF, "deny_c"),                           # d: same three-remedy text as c (round 9)
])
def test_r22_unmapped_branches_apply_to_the_helper_model(hook, home, tmp_path, model, self_lineage, expect):
    set_lineage(home, self_lineage)
    parent, _ = sub_layout(tmp_path, [], [call_row(model, "toolu_01")])
    got = out(hook.decide(sub_pay(parent), home))
    if expect == "deny":
        assert got == ("deny", helper_deny_unmapped_text(THIS_CALL, AGENT_TYPE, AGENT_ID, model, self_lineage))
    elif expect == "deny_c":
        assert got == ("deny", helper_deny_unmapped_c_text(THIS_CALL, AGENT_TYPE, AGENT_ID, model, self_lineage))
    else:
        assert got == ("allow-context", notice_unmapped_text(
            THIS_CALL, model, self_lineage, helper=(AGENT_TYPE, AGENT_ID)))


# -- C14: the fallback reads the SUB-AGENT file, never the parent's

def test_c14_fallback_mismatch_from_the_subagent_file_denies_with_previous_reply_helper_text(fast, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5")], [asst("claude-haiku-5-5"), user()])
    assert out(fast.decide(sub_pay(parent), home)) == (
        "deny", helper_deny_text(PREVIOUS, AGENT_TYPE, AGENT_ID, "claude-haiku-5-5", "anthropic:haiku", SELF))


def test_c14_fallback_match_from_the_subagent_file_is_never_silent(fast, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-haiku-5-5")], [asst("claude-opus-5-5"), user()])
    assert out(fast.decide(sub_pay(parent), home)) == ("allow-context", unverified_text("fallback_newest_row"))


def test_c14_fallback_unmapped_helper_model_uses_the_previous_reply_wording(fast, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5")], [asst("mystery-9")])
    assert out(fast.decide(sub_pay(parent), home)) == (
        "deny", helper_deny_unmapped_c_text(PREVIOUS, AGENT_TYPE, AGENT_ID, "mystery-9", SELF))


# -- C15: missing / unreadable / invalid-id sub-agent file: allow, never silent, with its code

def test_c15_missing_subagent_file(fast, home, tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-haiku-5-5")])  # the parent would DENY if read
    assert out(fast.decide(sub_pay(parent), home)) == ("allow-context", unverified_text("subagent_transcript_missing"))


def test_c15_missing_subagent_directory_too(fast, home, tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-haiku-5-5")])
    (tmp_path / "sess-1").write_text("a file where the session directory should be")
    assert out(fast.decide(sub_pay(parent), home)) == ("allow-context", unverified_text("subagent_transcript_missing"))


def test_c15_unreadable_subagent_file_not_a_regular_file(fast, home, tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-haiku-5-5")])
    (tmp_path / "sess-1" / "subagents" / f"agent-{AGENT_ID}.jsonl").mkdir(parents=True)  # a directory
    assert out(fast.decide(sub_pay(parent), home)) == (
        "allow-context", unverified_text("subagent_transcript_unreadable"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_c15_a_fifo_subagent_file_is_unreadable_and_does_not_hang(fast, home, tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-haiku-5-5")])
    d = tmp_path / "sess-1" / "subagents"
    d.mkdir(parents=True)
    os.mkfifo(d / f"agent-{AGENT_ID}.jsonl")
    assert out(fast.decide(sub_pay(parent), home)) == (
        "allow-context", unverified_text("subagent_transcript_unreadable"))


@pytest.mark.parametrize("field,bad", [
    ("agent_id", "../x"), ("agent_id", ".."), ("agent_id", "a/b"), ("agent_id", "a\\b"), ("agent_id", "a\x00b"),
    ("agent_id", "/abs"), ("agent_id", ["x"]), ("agent_id", 12),
    ("session_id", "../x"), ("session_id", ".."), ("session_id", "a/b"), ("session_id", "a\\b"),
    ("session_id", "a\x00b"), ("session_id", None), ("session_id", ""),
])
def test_c15_invalid_ids_allow_unverified_and_read_nothing(fast, home, tmp_path, field, bad):
    parent, _ = sub_layout(tmp_path, [asst("claude-haiku-5-5")], [call_row("claude-haiku-5-5", "toolu_01")])
    p = sub_pay(parent)
    p[field] = bad
    assert out(fast.decide(p, home)) == ("allow-context", unverified_text("subagent_id_invalid"))


def test_c15_model_of_call_reports_each_code_directly(tmp_path):
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-opus-5-5")])
    assert sig.model_of_call(parent, "toolu_01", 0.05, 0.01, agent_id=AGENT_ID, session_id="sess-1") == (
        None, "fallback_newest_row", "subagent_transcript_missing")
    assert sig.model_of_call(parent, "toolu_01", 0.05, 0.01, agent_id="../x", session_id="sess-1") == (
        None, "fallback_newest_row", "subagent_id_invalid")
    assert sig.model_of_call(parent, "toolu_01", 0.05, 0.01, agent_id=AGENT_ID, session_id="a/b") == (
        None, "fallback_newest_row", "subagent_id_invalid")


# -- C17: the parent transcript is never read for a helper call

def test_c17_parent_newest_row_matches_while_the_subagent_file_mismatches_denies(fast, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [asst("claude-opus-5-5"), call_row("claude-opus-5-5", "toolu_01")],
                           [asst("claude-haiku-5-5"), call_row("claude-haiku-5-5", "toolu_01")])
    kind, text = out(fast.decide(sub_pay(parent), home))
    assert kind == "deny" and "claude-haiku-5-5" in text and "helper agent" in text


def test_c17_the_parent_calling_row_is_not_used_when_the_subagent_file_lacks_it(fast, home, tmp_path):
    """The parent holds the calling row (opus, MATCH); the helper's file does not: the HELPER file's newest
    row (haiku) decides, so the answer is a deny naming the previous reply."""
    parent, _ = sub_layout(tmp_path, [call_row("claude-opus-5-5", "toolu_01")], [asst("claude-haiku-5-5")])
    assert out(fast.decide(sub_pay(parent), home)) == (
        "deny", helper_deny_text(PREVIOUS, AGENT_TYPE, AGENT_ID, "claude-haiku-5-5", "anthropic:haiku", SELF))


def test_c17_the_main_session_call_still_reads_the_parent_file(hook, home, tmp_path):
    parent, _ = sub_layout(tmp_path, [call_row("claude-sonnet-5-5", "toolu_01")], [asst("claude-opus-5-5")])
    assert out(hook.decide(pay(tpath=parent, session="sess-1"), home)) == (
        "deny", deny_text(THIS_CALL, "claude-sonnet-5-5", "anthropic:sonnet", SELF, home))


# -- C16: no shipped agent spec that can WRITE to ENGRAM pins a model (R2.4)

AGENT_SPEC_DIR = SRC_ENGRAM / "agents" / "claude"   # tiers.json ships agents/claude/<f>.md as agents/<f>.md


def _has_frontmatter(text):
    lines = text.splitlines()
    return bool(lines) and lines[0].strip() == "---"


def _frontmatter_fields(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", ln)
        if m:
            fields[m.group(1)] = m.group(2).strip()
    return fields


def _tool_names(tools_value):
    v = tools_value.strip()
    if v.startswith("[") and v.endswith("]"):
        v = v[1:-1]
    return {t.strip().strip("'\"") for t in v.split(",") if t.strip()}


def _write_tool_full_names():
    d = json.loads(TOOL_LIST_JSON.read_text(encoding="utf-8"))
    return {p + n for p in d["prefixes"] for n in d["write_tools"]}


def writer_specs_with_a_model(spec_dir):
    """({spec names naming an ENGRAM write tool}, [those that also carry a `model:` line])."""
    writers = _write_tool_full_names()
    named, pinned = set(), []
    for f in sorted(Path(spec_dir).glob("*.md")):
        text = f.read_text(encoding="utf-8")
        if not _has_frontmatter(text):
            continue   # not an agent spec (e.g. README.md)
        fm = _frontmatter_fields(text)
        # no `tools:` line: Claude Code gives the agent EVERY tool, ENGRAM write tools included
        if "tools" not in fm or _tool_names(fm["tools"]) & writers:
            named.add(f.stem)
            if "model" in fm:
                pinned.append(f.stem)
    return named, pinned


def test_c16_every_shipped_agent_spec_that_can_write_to_engram_has_no_model_line():
    named, pinned = writer_specs_with_a_model(AGENT_SPEC_DIR)
    assert "engram-dream-master" in named, "the check found no writer: its own parse is broken"
    assert pinned == [], (f"agent specs that name an ENGRAM write tool AND pin `model:`: {pinned}. A helper that "
                          f"writes must run on the session's model (the gate denies another family): decide first.")


def test_c16_the_shipped_set_today_is_the_dream_master_only():
    named, _ = writer_specs_with_a_model(AGENT_SPEC_DIR)
    assert named == {"engram-dream-master"}


def _plant(d, name, tools, model=None):
    lines = ["---", f"name: {name}", "description: planted", f"tools: {tools}"]
    if model:
        lines.append(f"model: {model}")
    lines += ["---", "body", ""]
    (d / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")


def test_c16_a_planted_writer_with_a_model_line_is_flagged(tmp_path):
    _plant(tmp_path, "planted-writer", "Read, mcp__engram__engram_add_observation", model="sonnet")
    _plant(tmp_path, "planted-plugin-prefix", "Read, mcp__plugin_engram_engram__engram_add_edge", model="sonnet")
    _plant(tmp_path, "planted-ok", "Read, mcp__engram__engram_add_observation")
    named, pinned = writer_specs_with_a_model(tmp_path)
    assert named == {"planted-writer", "planted-plugin-prefix", "planted-ok"}
    assert pinned == ["planted-plugin-prefix", "planted-writer"]


def test_c16_matching_is_by_exact_tool_name_not_prefix(tmp_path):
    """`engram_focus` is a write tool; `engram_focus_sets` is read-only and must not be mistaken for it."""
    assert "mcp__engram__engram_focus" in _write_tool_full_names()
    assert "mcp__engram__engram_focus_sets" not in _write_tool_full_names()
    _plant(tmp_path, "reads-focus-sets", "Read, mcp__engram__engram_focus_sets, mcp__engram__engram_query",
           model="sonnet")
    _plant(tmp_path, "writes-focus", "[Read, mcp__engram__engram_focus]", model="sonnet")
    named, pinned = writer_specs_with_a_model(tmp_path)
    assert named == {"writes-focus"} and pinned == ["writes-focus"]


def test_c16_a_spec_with_frontmatter_and_no_tools_line_inherits_every_tool_so_it_is_a_writer(tmp_path):
    (tmp_path / "x.md").write_text("---\nname: x\nmodel: sonnet\n---\nbody\n", encoding="utf-8")
    (tmp_path / "y.md").write_text("---\nname: y\n---\nbody\n", encoding="utf-8")
    named, pinned = writer_specs_with_a_model(tmp_path)
    assert named == {"x", "y"} and pinned == ["x"]


def test_c16_a_file_without_frontmatter_is_not_an_agent_spec(tmp_path):
    (tmp_path / "README.md").write_text("# Agents\n\nmodel: sonnet\ntools: none\n", encoding="utf-8")
    assert writer_specs_with_a_model(tmp_path) == (set(), [])


# -- Round 7 (Kepler, crossing 27718): the write-gate hook prints its notice on a relative ENGRAM_HOME even though
# the shipped server routes refuse to start there.  Premise: "the ENGRAM MCP server never starts with a relative
# ENGRAM_HOME", pinned on both start routes so a change that lets it start turns red.
#   launcher route: tests/test_launchers_relative_engram_home_3863.py
#       ::test_L1_L5_a_relative_engram_home_is_refused_before_any_side_effect[src/engram/launch-engram-server.sh-*]
#       (exact rc 2, the refusal line on stderr, empty stdout, nothing created, no external command run, so no
#       server can start); not duplicated here.
#   direct route: the cell below.

def test_r7_a_direct_server_start_on_a_relative_engram_home_refuses_non_zero_and_serves_nothing(tmp_path):
    if importlib.util.find_spec("fastmcp") is None:
        pytest.skip("fastmcp is not importable in this interpreter; server.py cannot reach the home resolution")
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "ENGRAM_HOME": "rel/home", "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, str(SRC_ENGRAM / "server.py")], input="", capture_output=True,
                          text=True, env=env, cwd=str(cwd), timeout=60)
    assert done.returncode != 0, (done.returncode, done.stderr[-400:])
    assert done.stdout == "", done.stdout[:300]
    assert "ENGRAM_HOME must be an absolute path, got 'rel/home'" in done.stderr, done.stderr[-400:]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["cwd", "home"]


# ====================================================================== bounded additionalContext (dev red from #4613)
# Contract (written before the fix).  Site A (`_unverified`) renders its notice with `_hooklib.emit_context`
# (trailer first, notice whole).  Site B (`_emit_import_failure`) stays stdlib-only and writes ONE constant
# sentence, `_IMPORT_FAILED_TEXT`, whose length is pinned here because the bounded renderer is unavailable there.

IMPORT_FAILED_TEXT = (
    "ENGRAM model-family gate: this write went through UNVERIFIED (`gate_import_failed`): the gate's own "
    "helper modules failed to import, so it could not check which model made the call. Tell the human: the "
    "ENGRAM plugin install may be broken.")

SITE_A_CODES = [
    "config_unreadable", "self_lineage_malformed", "transcript_path_missing", "transcript_not_found",
    "transcript_unreadable", "budget_expired_no_row", "no_model_row", "window_exceeded", "internal_error",
    "unmapped_model", "fallback_newest_row", "subagent_transcript_missing", "subagent_transcript_unreadable",
    "subagent_id_invalid",
]


def expected_notice(code):
    """The notice text a site-A scenario prints: the generic one, except `unmapped_model` (#5319), whose
    scenario (`_site_a_payload`) is the id `claude-opus-5 beta` on the default seat."""
    if code == "unmapped_model":
        return notice_unmapped_text(THIS_CALL, "claude-opus-5 beta", SELF)
    return unverified_text(code)


def _head_budget_floor():
    """UNMEASURED_HARNESS_FLOOR["head_budget"], read from `_harness` at TEST time."""
    return _load(HOOK_DIR / "_harness.py", "engram_harness_for_gate_test").UNMEASURED_HARNESS_FLOOR["head_budget"]


def _site_a_payload(code, fast, home, tmp_path, monkeypatch):
    """A payload that makes `fast.decide` reach `_unverified(code)` (one scenario per code `decide()` can emit)."""
    one_call = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-sonnet-5-5", "toolu_01")])
    if code == "config_unreadable":
        (home / "config.json").write_text("{not json", encoding="utf-8")
        return pay(tpath=one_call)
    if code == "self_lineage_malformed":
        set_lineage(home, "opus")
        return pay(tpath=one_call)
    if code == "transcript_path_missing":
        return pay()
    if code == "transcript_not_found":
        return pay(tpath=tmp_path / "nope")
    if code == "transcript_unreadable":
        return pay(tpath=tmp_path)
    if code == "budget_expired_no_row":
        return pay(tpath=write_jsonl(tmp_path / "a.jsonl", [user()]))
    if code == "no_model_row":
        return pay(tpath=write_jsonl(tmp_path / "b.jsonl", [call_row(None, "toolu_01")]))
    if code == "window_exceeded":
        return pay(tpath=write_jsonl(tmp_path / "c.jsonl", [user("p" * 300_000)]))
    if code == "internal_error":
        fast._load_runtime()

        def boom(*a, **k):
            raise RuntimeError("forced")

        monkeypatch.setattr(fast, "model_of_call", boom)
        return pay(tpath=one_call)
    if code == "unmapped_model":
        return pay(tpath=_call(tmp_path, "claude-opus-5 beta"))
    if code == "fallback_newest_row":
        return pay(tpath=write_jsonl(tmp_path / "d.jsonl", [asst("claude-opus-5-5"), user()]))
    parent = write_jsonl(tmp_path / "sess-1.jsonl", [asst("claude-haiku-5-5")])
    if code == "subagent_transcript_missing":
        return sub_pay(parent)
    if code == "subagent_transcript_unreadable":
        (tmp_path / "sess-1" / "subagents" / f"agent-{AGENT_ID}.jsonl").mkdir(parents=True)
        return sub_pay(parent)
    if code == "subagent_id_invalid":
        return sub_pay(parent, agent_id="../x")
    raise AssertionError(code)


@pytest.mark.parametrize("code", SITE_A_CODES)
def test_k1_site_a_block_starts_with_the_trailer_and_carries_the_whole_notice(fast, home, tmp_path, monkeypatch,
                                                                              code):
    res = fast.decide(_site_a_payload(code, fast, home, tmp_path, monkeypatch), home)
    assert res is not None, code
    text = res["hookSpecificOutput"]["additionalContext"]
    assert TRAILER_RE.match(text), (code, text)
    assert expected_notice(code) in text, (code, text)                 # never silent: the notice is NOT cut
    assert fast._unverified_text(code) == unverified_text(code)        # the code-only text is unchanged (L9)
    assert len(expected_notice(code)) < _head_budget_floor(), code     # fits the floor head budget


def test_k2_site_b_constant_is_exact_short_and_the_function_is_stdlib_only(hook):
    assert hook._IMPORT_FAILED_TEXT == IMPORT_FAILED_TEXT
    assert len(hook._IMPORT_FAILED_TEXT) <= _head_budget_floor()
    tree = ast.parse(PRETOOL_FILE.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_emit_import_failure")
    seen = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name):
            seen.add(n.id)
        elif isinstance(n, ast.Attribute):
            seen.add(n.attr)
        elif isinstance(n, ast.Import):
            seen.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            seen.add(n.module or "")
            seen.update(a.name for a in n.names)
    banned = [x for x in seen if any(b in x for b in ("_harness", "_hooklib", "emit_context", "get_harness_budgets",
                                                      "detect_harness"))]
    assert not banned, banned


@pytest.mark.parametrize("code", SITE_A_CODES)
def test_k2b_healthy_imports_never_take_site_b_and_every_notice_carries_the_trailer(
        fast, home, tmp_path, monkeypatch, capsys, code):
    import io
    assert fast._IMPORT_ERROR is None
    calls = []
    monkeypatch.setattr(fast, "_emit_import_failure", lambda *a, **k: calls.append((a, k)))
    payload = _site_a_payload(code, fast, home, tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert fast.main() == 0
    assert calls == [], code
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(lines) == 1, (code, lines)
    text = json.loads(lines[0])["hookSpecificOutput"]["additionalContext"]
    assert TRAILER_RE.match(text) and expected_notice(code) in text, (code, text)


def test_k4_the_test_map_selects_the_bounds_test_for_the_model_gate_hook_and_for_a_new_hook():
    spec = importlib.util.spec_from_file_location("rtt_for_gate_test", str(REPO / "src/engram/tools/run_touched_tests.py"))
    rtt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rtt)
    tmap = json.loads((SRC_ENGRAM / "packaging" / "test-map.json").read_text(encoding="utf-8"))
    for changed in ("src/engram/hooks/claude/engram-model-gate-pretool.py",
                    "src/engram/hooks/claude/engram-model-gate-prompt.py",
                    "src/engram/hooks/claude/engram-a-hook-nobody-has-written-yet.py"):
        selected, full = rtt._resolve_convention_map(changed, tmap, str(REPO))
        assert not full, changed
        assert "tests/test_hook_injection_bounds.py" in selected, (changed, sorted(selected))


BOUNDS_K5 = "tests/test_hook_injection_bounds.py"


def _k5_row_problem(got, was, bounds, by_directory, is_new_row, repo):
    """Return None when a hook row's selection is acceptable, else a reason string.

    A row origin/dev's map already has keeps EXACT equality with dev's selection + bounds + directory tests.
    A row dev lacks (a new hook, selecting its own test) may select a SUPERSET of that, but every extra test
    must exist in the repo. A full-suite request keeps its current rule (equality) either way."""
    want = (set(), True) if was[1] else (was[0] | {bounds} | by_directory, False)
    if not is_new_row or was[1]:
        return None if got == want else "existing row differs from dev + bounds + directories"
    if got[1]:
        return "new row requested a full-suite run"
    if not want[0] <= got[0]:
        return "new row dropped: " + ", ".join(sorted(want[0] - got[0]))
    missing = sorted(t for t in got[0] - want[0] if not (Path(repo) / t).is_file())
    if missing:
        return "new row names a test file that does not exist: " + ", ".join(missing)
    return None


def test_k5a_a_new_row_selecting_dev_plus_its_own_existing_test_passes():
    want = {"tests/a.py", BOUNDS_K5, "tests/dir.py"}
    got = (want | {"tests/test_model_gate_4596.py"}, False)
    assert _k5_row_problem(got, ({"tests/a.py"}, False), BOUNDS_K5, {"tests/dir.py"}, True, REPO) is None


def test_k5b_a_new_row_that_drops_the_bounds_test_fails():
    got = ({"tests/a.py", "tests/dir.py", "tests/test_model_gate_4596.py"}, False)
    why = _k5_row_problem(got, ({"tests/a.py"}, False), BOUNDS_K5, {"tests/dir.py"}, True, REPO)
    assert why and BOUNDS_K5 in why


def test_k5c_a_new_row_naming_a_nonexistent_test_file_fails():
    got = ({"tests/a.py", BOUNDS_K5, "tests/typo_nope_4967.py"}, False)
    why = _k5_row_problem(got, ({"tests/a.py"}, False), BOUNDS_K5, set(), True, REPO)
    assert why and "typo_nope_4967" in why


def test_k5d_an_existing_row_that_adds_an_extra_test_still_fails_equality():
    got = ({"tests/a.py", BOUNDS_K5, "tests/test_model_gate_4596.py"}, False)
    assert _k5_row_problem(got, ({"tests/a.py"}, False), BOUNDS_K5, set(), False, REPO)
    exact = ({"tests/a.py", BOUNDS_K5}, False)
    assert _k5_row_problem(exact, ({"tests/a.py"}, False), BOUNDS_K5, set(), False, REPO) is None


def _k5_rows_problems(rtt, tmap, dev, census, bounds, repo):
    """The k5 caller: for every specific `hooks/claude/<file>` row of tmap, decide is_new_row (the row's
    pattern is absent from dev's map) and collect `_k5_row_problem` results. Returns (rows_checked, problems)."""
    pats = [r.get("path_prefix_or_glob", "") for r in tmap["mappings"]]
    dev_pats = {r.get("path_prefix_or_glob", "") for r in dev["mappings"]}
    checked = 0
    problems = []
    for p in pats:
        if not p.startswith("hooks/claude/") or p == "hooks/claude/":
            continue
        path = "src/engram/" + p
        got = rtt._resolve_convention_map(path, tmap, repo)
        was = rtt._resolve_convention_map(path, dev, repo)
        by_directory = {t for t, info in census.items() if any(path.startswith(d + "/") for d in info["dirs"])}
        # A full-suite request carries no selection; everything else gains the bounds test and the directory tests.
        # A row dev's map lacks (a new hook with its own test) may select a superset; see _k5_row_problem.
        problem = _k5_row_problem(got, was, bounds, by_directory, p not in dev_pats, repo)
        if problem is not None:
            problems.append((p, problem, sorted(got[0])))
        checked += 1
    return checked, problems


def test_k5e_the_caller_decides_new_row_by_the_pattern_missing_from_dev(tmp_path):
    """Pins the caller's `p not in dev_pats`, which k5a-d (they pass is_new_row by hand) leave open.
    Smallest construction: two hook rows that both select dev's selection plus an extra test. `old.py` is in
    dev's map, so its extra test must be flagged (a mutant treating every row as new passes it); `new.py` is
    absent from dev's map, so its extra test must pass (a mutant treating no row as new flags it)."""
    spec = importlib.util.spec_from_file_location("rtt_for_gate_test_k5e", str(REPO / "src/engram/tools/run_touched_tests.py"))
    rtt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rtt)
    (tmp_path / "tests").mkdir()
    for name in ("a.py", "extra.py", "test_hook_injection_bounds.py"):
        (tmp_path / "tests" / name).write_text("")
    superset = ["tests/a.py", BOUNDS_K5, "tests/extra.py"]
    dev = {"mappings": [{"path_prefix_or_glob": "hooks/claude/old.py", "test_globs": ["tests/a.py"]}]}
    tmap = {"mappings": [{"path_prefix_or_glob": "hooks/claude/old.py", "test_globs": superset},
                         {"path_prefix_or_glob": "hooks/claude/new.py", "test_globs": superset}]}
    checked, problems = _k5_rows_problems(rtt, tmap, dev, {}, BOUNDS_K5, str(tmp_path))
    assert checked == 2
    assert [p for p, _, _ in problems] == ["hooks/claude/old.py"], problems


def test_k5_the_catch_all_row_exists_and_every_specific_hook_row_selects_dev_plus_the_bounds_test():
    """The runner takes the UNION of every matching row, so the catch-all's position no longer matters and a
    specific `hooks/claude/` row also selects the catch-all's test. Every specific row must therefore select
    what origin/dev's map selected for its hook, plus the bounds test, plus the narrow-directory enumerators the
    2026-11-18 census directory rows select for a file under `src/engram/hooks/` (read off the census fixture)."""
    bounds = "tests/test_hook_injection_bounds.py"
    spec = importlib.util.spec_from_file_location("rtt_for_gate_test_k5", str(REPO / "src/engram/tools/run_touched_tests.py"))
    rtt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rtt)
    tmap = json.loads((SRC_ENGRAM / "packaging" / "test-map.json").read_text(encoding="utf-8"))
    pats = [r.get("path_prefix_or_glob", "") for r in tmap["mappings"]]
    catch_all = [r for r in tmap["mappings"] if r.get("path_prefix_or_glob") == "hooks/claude/"]
    assert len(catch_all) == 1, "the hooks/claude/ catch-all row must exist exactly once"
    assert bounds in catch_all[0]["test_globs"], catch_all[0]
    # The map as dev had it where this branch forked, not the moving tip (#5202): a branch that does not touch
    # the map must not go red because dev's rows moved. A PR that changes a row still compares against the fork.
    dev = json.loads(merge_base_text_or_skip(REPO, "src/engram/packaging/test-map.json", skip_if_ancestor=False))
    census = json.loads((REPO / "tests" / "fixtures" / "narrow_enumerators_census_2026-11-18.json")
                        .read_text(encoding="utf-8"))["tests"]
    checked, problems = _k5_rows_problems(rtt, tmap, dev, census, bounds, str(REPO))
    assert not problems, problems
    assert checked >= 30, checked


# ====================================================================== #5319 slice A: the notice names the id; the denies name their reason
# Contract (written before the build; run red on the unchanged hook).  Part of #5319 (slice B records on a node,
# a separate design).  Text only: no cell here changes which ids allow or deny.
#   C1  the unmapped_model notice names the id, says it is not in the model table, names the remedy
#   C2  every _unmapped deny keeps its remedy and adds its branch's own reason (helper variants too)
#   C3  ONE printer rule for any id the gate prints; L3: the bracket suffix is never printed
#   C4  length maxima, pinned with a 120-character id       C5/L5 import set       C6 deployed layout
# Fixture ids are measured ones (already used above), except `llama-gpt-70b`, which is SYNTHETIC: a deny probe
# (a foreign first token with the seat's family word), named by the security read.

def _run(hook, home, tmp_path, model, lineage=SELF):
    set_lineage(home, lineage)
    return out(hook.decide(pay(tpath=_call(tmp_path, model)), home))


# -- C1: the notice (branches b and c-own), literal clauses plus the exact text

def test_5319_c1_notice_names_the_id_the_table_and_the_remedy(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "gpt-neox-20b", "openai:gpt")
    assert kind == "allow-context"
    assert "`gpt-neox-20b`" in text                                   # (i) the raw id, so it cannot go generic
    assert "is not in the model table" in text                        # (ii)
    assert "a reviewed row" in text and "`_NON_CLAUDE_MODEL_TABLE`" in text and "`engram_trust.py`" in text  # (iii)
    assert "could not confirm which model made the call" not in text  # the model WAS read
    assert text == notice_unmapped_text(THIS_CALL, "gpt-neox-20b", "openai:gpt")


def test_5319_c1_notice_branch_b_and_c_own_carry_the_id(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "anthropic-opus-6")       # c-own
    assert kind == "allow-context" and "`anthropic-opus-6`" in text
    assert "could not confirm which model made the call" not in text
    kind, text = _run(hook, home, tmp_path, "claude-opus-5 beta")     # b (a space: printed as a placeholder)
    assert kind == "allow-context" and "claude-opus-5 beta" not in text
    assert placeholder_of("claude-opus-5 beta") in text


def test_5319_c1_notice_from_the_fallback_uses_the_previous_reply_lead(fast, home, tmp_path):
    t = write_jsonl(tmp_path / "t.jsonl", [asst("anthropic-opus-6")])
    kind, text = out(fast.decide(pay(tpath=t), home))
    assert kind == "allow-context" and text.startswith(
        "ENGRAM model-family gate: this write went through UNVERIFIED (`unmapped_model`): The previous reply in "
        "this session came from model `anthropic-opus-6`")


def test_5319_c1_every_other_unverified_code_keeps_its_text_byte_identical(hook):
    """Pins two of them, as literal strings: the code-only text is untouched."""
    assert hook._unverified_text("no_model_row") == (
        "ENGRAM model-family gate: this write went through UNVERIFIED (`no_model_row`): the gate could not "
        "confirm which model made the call.")
    assert hook._unverified_text("fallback_newest_row") == (
        "ENGRAM model-family gate: this write went through UNVERIFIED (`fallback_newest_row`): the gate could "
        "not confirm which model made the call.")


def test_5319_l9_unmapped_model_without_an_id_keeps_todays_text(hook):
    """`_unverified("unmapped_model")` is reached only from `_unmapped`, with an id.  A path that emits the
    code without an id keeps the code-only text (the old sentence)."""
    assert hook._unverified_text("unmapped_model") == (
        "ENGRAM model-family gate: this write went through UNVERIFIED (`unmapped_model`): the gate could not "
        "confirm which model made the call.")
    block = hook._unverified("unmapped_model")["hookSpecificOutput"]["additionalContext"]
    assert unverified_text("unmapped_model") in block


def test_5319_l1_helper_notice_has_the_helper_lead(hook, home, tmp_path):
    set_lineage(home, SELF)
    parent, _ = sub_layout(tmp_path, [], [call_row("anthropic-opus-6", "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent), home))
    assert kind == "allow-context"
    assert ("This call came from a helper agent (`engram:engram-dream-master`, id `a1b2c3d4e5f6ghij`) running "
            "on model `anthropic-opus-6`, which is not in the model table") in text
    assert text == notice_unmapped_text(THIS_CALL, "anthropic-opus-6", SELF, helper=(AGENT_TYPE, AGENT_ID))


# -- C2: one cell per branch, the reason clause as a literal, beside the unchanged remedy

def test_5319_c2_branch_a_reason(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "claude-Opus-5", "openai:gpt")
    assert kind == "deny"
    assert "The id's provider is `anthropic`, not this seat's provider `openai`." in text
    assert "relaunch the session on a `openai:gpt` model" in text and "add its exact id" not in text
    assert text == deny_unmapped_text(THIS_CALL, "claude-Opus-5", "openai:gpt", home)


def test_5319_c2_branch_c_foreign_reason_names_the_first_token_and_the_seats_own(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "opus-6")
    assert kind == "deny"
    assert "The id's first token `opus` is not one of this seat's own first tokens (`anthropic`, `claude`)." in text
    assert text == deny_unmapped_c_text(THIS_CALL, "opus-6", SELF, home)


def test_5319_c2_branch_d_reason_names_the_family_word(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "o5-mini", "openai:gpt")
    assert kind == "deny"
    assert "The family word `gpt` is not a token of the id." in text
    assert text == deny_unmapped_c_text(THIS_CALL, "o5-mini", "openai:gpt", home)


@pytest.mark.parametrize("model,lineage,reason", [
    ("o5-mini", "openai:gpt", "The family word `gpt` is not a token of the id."),
    # SYNTHETIC deny probe (not a measured id): foreign first token, the seat's family word present
    ("llama-gpt-70b", "openai:gpt", "The id's first token `llama` is not one of this seat's own first tokens"),
    ("opus-6", SELF, "The id's first token `opus` is not one of this seat's own first tokens"),
    ("ds-v5-flash", "deepseek:flash", "The id's first token `ds` is not one of this seat's own first tokens"),
    ("deepseek-v5-pro", "deepseek:flash", "The family word `flash` is not a token of the id."),
])
def test_5319_stay_denied_with_the_c2_reason(hook, home, tmp_path, model, lineage, reason):
    kind, text = _run(hook, home, tmp_path, model, lineage)
    assert kind == "deny" and reason in text
    assert text == deny_unmapped_c_text(THIS_CALL, model, lineage, home)
    assert "add its exact id to the model table" in text              # the remedy is still there


@pytest.mark.parametrize("model,lineage,reason", [
    ("claude-Opus-5", "openai:gpt", "The id's provider is `anthropic`, not this seat's provider `openai`."),
    ("opus-6", SELF, "The id's first token `opus` is not one of this seat's own first tokens"),
    ("o5-mini", "openai:gpt", "The family word `gpt` is not a token of the id."),
])
def test_5319_c2_helper_variants_carry_the_reason_clause(hook, home, tmp_path, model, lineage, reason):
    set_lineage(home, lineage)
    parent, _ = sub_layout(tmp_path, [], [call_row(model, "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent), home))
    assert kind == "deny" and reason in text and "helper agent" in text
    assert "The main session's own model is not affected by this block." in text
    if model == "claude-Opus-5":
        assert text == helper_deny_unmapped_text(THIS_CALL, AGENT_TYPE, AGENT_ID, model, lineage)
    else:
        assert text == helper_deny_unmapped_c_text(THIS_CALL, AGENT_TYPE, AGENT_ID, model, lineage)


def test_5319_l7_the_own_token_list_is_capped_and_each_token_goes_through_the_printer(hook, home, tmp_path,
                                                                                      monkeypatch):
    """A seat with many table rows: at most OWN_TOKEN_CAP (8) own first tokens are named, the rest counted."""
    hook._load_runtime()
    set_lineage(home, "acme:whiz")
    tab = sys.modules["engram_trust"]._NON_CLAUDE_MODEL_TABLE
    for i in range(12):
        monkeypatch.setitem(tab, f"t{i:02d}{'k' * 100}-x", ("acme", "whiz", "1"))
    monkeypatch.setitem(tab, "bad token-x", ("acme", "whiz", "1"))   # a first token with a space: a placeholder
    kind, text = out(hook.decide(pay(tpath=_call(tmp_path, "whiz-1")), home))
    assert kind == "deny"
    assert ", and 6 more)" in text                                   # 14 own tokens, 8 shown
    assert f"t05{'k' * 100}" in text and f"t06{'k' * 100}" not in text    # sorted, the first 8 only
    assert "bad token" not in text and placeholder_of("bad token") in text
    assert text == deny_unmapped_c_text(THIS_CALL, "whiz-1", "acme:whiz", home)


# -- C3: one printer rule, notice and deny alike (notice ids are branch b/c-own ids, deny ids are c-foreign)

BAD_IDS = [
    ("space", "anthropic-opus-6 x", "mystery-opus-6 x"),
    ("slash", "anthropic-opus-6/x", "mystery-opus-6/x"),
    ("inner newline", "anthropic-opus-6\nx", "mystery-opus-6\nx"),
    ("121 chars", "anthropic-opus-" + "9" * 106, "mystery-opus-" + "9" * 108),
]


@pytest.mark.parametrize("label,notice_id,deny_id", BAD_IDS, ids=[b[0].replace(" ", "_") for b in BAD_IDS])
def test_5319_c3_a_bad_id_prints_the_placeholder_never_the_raw_text(hook, home, tmp_path, label, notice_id, deny_id):
    assert len(notice_id) > 0 and (label != "121 chars" or len(notice_id) == len(deny_id) == 121)
    for mid, kind in ((notice_id, "allow-context"), (deny_id, "deny")):
        d = tmp_path / kind
        d.mkdir()
        got_kind, text = _run(hook, home, d, mid)
        assert got_kind == kind, (label, kind)
        assert placeholder_of(mid) in text, (label, kind)
        assert mid not in text and mid.replace("\n", " ") not in text, (label, kind)
        assert "\n" not in text, (label, kind)
        assert NOT_SHOWN_CLAUSE in text, (label, kind)                # the placeholder remedy clause (L4)
        assert "model_ids_seen" not in text                           # a dev-tier tool is never named


def test_5319_c3_the_120_char_boundary_prints_raw(hook, home, tmp_path):
    mid = "anthropic-opus-" + "9" * 105
    assert len(mid) == 120
    kind, text = _run(hook, home, tmp_path, mid)
    assert kind == "allow-context" and f"`{mid}`" in text and "<withheld" not in text


def test_5319_l2_a_trailing_newline_prints_the_stripped_id(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "anthropic-opus-6\n")
    assert kind == "allow-context"
    assert "`anthropic-opus-6`" in text and "<withheld" not in text and "\n" not in text
    assert text == notice_unmapped_text(THIS_CALL, "anthropic-opus-6", SELF)


@pytest.mark.parametrize("pad", [1, 40, 41, 5000])
def test_5319_l3_bracket_content_is_never_printed_whatever_its_length(hook, home, tmp_path, pad):
    content = "q" * pad
    kind, text = _run(hook, home, tmp_path, f"anthropic-opus-6[{content}]")
    assert kind == "allow-context" and "q" * 5 not in text and "[" not in text and "]" not in text
    assert "`anthropic-opus-6`" in text
    d = tmp_path / "deny"
    d.mkdir()
    kind, text = _run(hook, home, d, f"mystery-opus-6[{content}]")
    assert kind == "deny" and "q" * 5 not in text and "[" not in text and "]" not in text
    assert "`mystery-opus-6`" in text


def test_5319_c3_the_mapped_deny_prints_through_the_same_rule(hook, home, tmp_path):
    """`_deny_text` (a mapped id of another family) is bound too: a bracket suffix is not printed."""
    kind, text = _run(hook, home, tmp_path, "claude-sonnet-5-5[" + "q" * 300 + "]")
    assert kind == "deny" and "`claude-sonnet-5-5`" in text and "q" * 5 not in text


def test_5319_c3_a_fragment_inside_a_reason_goes_through_the_same_rule(hook, home, tmp_path, monkeypatch):
    """The parsed provider is printed through the rule, never raw (a fragment is a printed id too)."""
    fake = lambda m: {"provider": "p q", "family": m, "version": ""}  # noqa: E731
    monkeypatch.setattr(sys.modules["engram_trust"], "_parse_model_id", fake)
    monkeypatch.setattr(hook, "_parse_model_id", fake)
    kind, text = _run(hook, home, tmp_path, "mystery-opus-6", "openai:gpt")
    assert kind == "deny" and "p q" not in text
    assert f"The id's provider is `{placeholder_of('p q')}`" in text


@pytest.mark.parametrize("label,token", [("space", "a b"), ("slash", "a/b"), ("over 120", "m" * 130)],
                         ids=["space", "slash", "over_120"])
def test_5319_c3_the_c_foreign_reasons_first_token_goes_through_the_printer(hook, home, tmp_path, label, token):
    """Branch c-foreign prints the id's first ``-`` token inside the reason; a token that fails the charset or
    the length bound prints as its placeholder, never raw (the first token is the one fragment whose length an
    id's writer controls)."""
    kind, text = _run(hook, home, tmp_path, f"{token}-opus-9")
    assert kind == "deny"
    assert f"The id's first token `{placeholder_of(token)}` is not one of this seat's own first tokens" in text
    assert token not in text, label


def test_5319_c3_the_placeholder_clause_is_true_for_a_long_id_with_valid_characters(hook, home, tmp_path):
    mid = "anthropic-opus-" + "9" * 106                       # 121 characters, every one allowed
    assert len(mid) == 121 and re.fullmatch(r"[A-Za-z0-9._:@-]+", mid)
    kind, text = _run(hook, home, tmp_path, mid)
    assert kind == "allow-context" and placeholder_of(mid) in text and mid not in text
    assert "The id is outside the allowed form (characters or length) and is not shown" in text
    assert "characters outside the allowed set" not in text


def test_5319_l7_exactly_the_cap_of_own_tokens_has_no_more_tail(hook, home, tmp_path, monkeypatch):
    """OWN_TOKEN_CAP (8) own tokens are all named and nothing is counted as hidden; one more makes a tail."""
    hook._load_runtime()
    set_lineage(home, "acme:whiz")
    tab = sys.modules["engram_trust"]._NON_CLAUDE_MODEL_TABLE
    for i in range(OWN_TOKEN_CAP - 1):                          # plus the provider `acme`: exactly the cap
        monkeypatch.setitem(tab, f"t{i}-x", ("acme", "whiz", "1"))
    kind, text = out(hook.decide(pay(tpath=_call(tmp_path, "whiz-1")), home))
    assert kind == "deny" and text == deny_unmapped_c_text(THIS_CALL, "whiz-1", "acme:whiz", home)
    assert len(own_tokens_clause("acme:whiz").split(", ")) == OWN_TOKEN_CAP
    assert "`t6`" in text and "more" not in text.split("tokens (")[1].split(").")[0]
    d = tmp_path / "plus_one"
    d.mkdir()
    monkeypatch.setitem(tab, "t7-x", ("acme", "whiz", "1"))
    kind, text = out(hook.decide(pay(tpath=_call(d, "whiz-1")), home))
    assert kind == "deny" and ", and 1 more)." in text


def test_5319_l2_a_space_before_the_bracket_suffix_prints_the_stripped_id(hook, home, tmp_path):
    kind, text = _run(hook, home, tmp_path, "anthropic-opus-6 [1m]")
    assert kind == "allow-context"
    assert "`anthropic-opus-6`" in text and "<withheld" not in text and "[1m]" not in text
    assert text == notice_unmapped_text(THIS_CALL, "anthropic-opus-6", SELF)


# -- C5 / L5: the printer adds no module to the hook's import set, and is stdlib-only.  No hard-coded module set
# (it differs across Python versions); two facts are pinned instead.

SIGNATURE_FILE = SRC_ENGRAM / "engram_signature.py"
SIGNATURE_BASELINE_IMPORTS = {"__future__", "json", "os", "time", "dataclasses", "pathlib"}   # before #5319


def test_5319_l5a_a_mapped_own_family_allow_does_not_import_the_dev_tier_tool(home, tmp_path):
    """Fresh subprocess: a mapped own-family allow (silent) never imports `model_ids_seen` (dev tier)."""
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("claude-opus-5-5", "toolu_01")])
    code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('gate_under_test', {str(PRETOOL_FILE)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"res = m.decide(json.loads({json.dumps(json.dumps(pay(tpath=t)))}), {str(home)!r})\n"
        "print(json.dumps({'res': res, 'seen': 'model_ids_seen' in sys.modules}))\n")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env["ENGRAM_HOME"] = str(home)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=str(tmp_path),
                          timeout=60)
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got == {"res": None, "seen": False}


def test_5319_l5b_the_printers_module_imports_only_re_and_hashlib_beyond_its_old_set():
    """Read with `ast`: every top-level import of engram_signature.py is standard library, and what #5319 added
    to the module's old import set is a subset of {re, hashlib}."""
    tree = ast.parse(SIGNATURE_FILE.read_text(encoding="utf-8"))
    mods = set()
    for n in tree.body:
        if isinstance(n, ast.Import):
            mods.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            mods.add((n.module or "").split(".")[0])
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods
    assert mods - SIGNATURE_BASELINE_IMPORTS <= {"re", "hashlib"}, mods
    assert {"re", "hashlib"} <= mods                       # the printer is in this module, not elsewhere


def test_5319_c3_one_place_the_tool_uses_the_signature_modules_printer():
    """The rule lives in ONE place: `model_ids_seen` re-uses engram_signature's objects, it holds no copy."""
    spec = importlib.util.spec_from_file_location("mis_for_5319", REPO / "src" / "engram" / "tools" / "model_ids_seen.py")
    mis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mis)
    for name in ("_DISPLAYABLE_RE", "_RAW_RE", "displayable", "placeholder"):
        assert getattr(mis, name) is getattr(sig, name), name
    src = (REPO / "src" / "engram" / "tools" / "model_ids_seen.py").read_text(encoding="utf-8")
    assert 're.compile(r"^[A-Za-z0-9._:@-]{1,120}$")' not in src and "hashlib.sha256(stripped_id" not in src


@pytest.mark.parametrize("text,ok", [("a" * 120, True), ("a" * 121, False), ("abc\n", False), ("a\nb", False),
                                     ("a b", False), ("a/b", False), ("", False), ("gpt-6.1-sol", True)])
def test_5319_l2_displayable_is_a_fullmatch(text, ok):
    """Keeps `fullmatch`: with `.match` the `$` would accept a trailing newline (`abc\\n`)."""
    assert sig.displayable(text) is ok


def test_5319_c3_placeholder_shape():
    assert sig.placeholder("a b") == placeholder_of("a b")


# -- C6: the deployed (flattened) layout, CLAUDE_PLUGIN_ROOT unset, the dev tier absent

def _tier_of(path):
    tiers = json.loads((REPO / "src" / "build" / "packaging" / "tiers.json").read_text(encoding="utf-8"))
    rows = [r for r in tiers["mechanisms"] if r.get("path") == path]
    assert len(rows) == 1, (path, rows)
    return rows[0]["tier"]


def test_5319_c6_the_printers_module_ships_at_the_hooks_tier_or_below():
    order = {"essential": 0, "convenience": 1, "dev": 2}
    hook_tier = _tier_of("hooks/claude/engram-model-gate-pretool.py")
    assert hook_tier == "essential" and _tier_of("engram_signature.py") == "essential"
    assert order[_tier_of("engram_signature.py")] <= order[hook_tier]


def test_5319_c6_a_deployed_layout_reaches_the_printer_on_a_notice(home, tmp_path):
    """hooks/ beside the runtime modules, CLAUDE_PLUGIN_ROOT unset, and no model_ids_seen.py (dev tier)."""
    root = tmp_path / "deployed"
    root.mkdir()
    copy_runtime(root)
    (root / "tools" / "model_ids_seen.py").unlink()        # dev tier: absent from a deployed tree
    copy_hooks_flat(root)
    t = write_jsonl(tmp_path / "t.jsonl", [call_row("anthropic-opus-6 x", "toolu_01")])
    done = run_hook(home, pay(tpath=t), root / "hooks" / PRETOOL_FILE.name, cwd=str(tmp_path))
    assert (done.returncode, done.stderr) == (0, "")
    kind, text = out(json.loads(done.stdout))
    assert kind == "allow-context"
    assert placeholder_of("anthropic-opus-6 x") in text and "anthropic-opus-6 x" not in text
    assert text == notice_unmapped_text(THIS_CALL, "anthropic-opus-6 x", SELF)


# -- C4: the length bound.  Each text is pinned with a 120-character id (the longest the printer shows raw) and
# with an id the printer replaces by its 33-character placeholder.  The pinned length EXCLUDES the seat's home path
# (it is in every main-session deny), the helper's own identity text (agent type and id come from the payload)
# and nothing else.  The seat's lineage is the shortest real one's length class; `self_lineage` is the config's own
# text, never the id's.

def _len_no_home(text, home):
    return len(text) - text.count(str(home)) * len(str(home))


_N120 = "anthropic-opus-" + "9" * 105          # branch b / c-own notice (seat anthropic:opus)
_A120 = "claude-Opus-" + "x" * 108             # branch a deny (seat openai:gpt)
_C120 = "m" * 115 + "-opus"                    # branch c-foreign deny (seat anthropic:opus): a 115-char first token
_D120 = "z" * 120                             # branch d deny (seat openai:gpt)
_M120 = "claude-sonnet-" + "9" * 106          # a mapped id of another family (seat anthropic:opus)
assert all(len(x) == 120 for x in (_N120, _A120, _C120, _D120, _M120))

# (name, id, lineage, helper?, pinned length)
C4_LENGTHS = [
    ("notice", _N120, SELF, False, 504), ("notice placeholder", _N120 + "/", SELF, False, 518),
    ("notice helper", _N120, SELF, True, 584), ("notice helper placeholder", _N120 + "/", SELF, True, 598),
    ("deny a", _A120, "openai:gpt", False, 547), ("deny a placeholder", _A120 + "/", "openai:gpt", False, 460),
    ("deny a helper", _A120, "openai:gpt", True, 595),
    ("deny a helper placeholder", _A120 + "/", "openai:gpt", True, 508),
    ("deny c", _C120, SELF, False, 1003), ("deny c placeholder", _C120 + "/", SELF, False, 772),
    ("deny c helper", _C120, SELF, True, 1070), ("deny c helper placeholder", _C120 + "/", SELF, True, 839),
    ("deny d", _D120, "openai:gpt", False, 832), ("deny d placeholder", _D120 + "/", "openai:gpt", False, 759),
    ("deny d helper", _D120, "openai:gpt", True, 899),
    ("deny d helper placeholder", _D120 + "/", "openai:gpt", True, 826),
    ("deny mapped", _M120, SELF, False, 502), ("deny mapped helper", _M120, SELF, True, 550),
]


@pytest.mark.parametrize("name,model,lineage,helper,pinned", C4_LENGTHS, ids=[c[0].replace(" ", "_") for c in C4_LENGTHS])
def test_5319_c4_the_text_length_is_pinned_with_a_120_char_id(hook, home, tmp_path, name, model, lineage, helper, pinned):
    set_lineage(home, lineage)
    if helper:
        parent, _ = sub_layout(tmp_path, [], [call_row(model, "toolu_01")])
        kind, text = out(hook.decide(sub_pay(parent), home))
    else:
        kind, text = out(hook.decide(pay(tpath=_call(tmp_path, model)), home))
    assert kind == ("allow-context" if name.startswith("notice") else "deny"), name
    assert _len_no_home(text, home) == pinned, (name, _len_no_home(text, home))
    if name.startswith("notice"):
        assert len(text) < _head_budget_floor(), name            # the notice is never cut by the bounded renderer


@pytest.mark.parametrize("n,main_len,helper_len", [(12, 1853, 1920), (400, 1855, 1922)])
def test_5319_c4_the_branch_c_maximum_with_the_own_token_cap(hook, home, tmp_path, monkeypatch, n, main_len,
                                                             helper_len):
    """The worst case of the c-foreign text: a seat with many table rows whose first tokens are 120 characters
    each.  Only OWN_TOKEN_CAP (8) are named, so the text grows only by the digits of the count ("and N more")."""
    hook._load_runtime()
    set_lineage(home, "acme:whiz")
    tab = sys.modules["engram_trust"]._NON_CLAUDE_MODEL_TABLE
    for i in range(n):
        monkeypatch.setitem(tab, f"t{i:03d}{'k' * 116}-x", ("acme", "whiz", "1"))
    model = "m" * 115 + "-whiz"
    kind, text = out(hook.decide(pay(tpath=_call(tmp_path, model)), home))
    assert kind == "deny" and _len_no_home(text, home) == main_len, _len_no_home(text, home)
    (tmp_path / "h").mkdir()
    parent, _ = sub_layout(tmp_path / "h", [], [call_row(model, "toolu_01")])
    kind, text = out(hook.decide(sub_pay(parent), home))
    assert kind == "deny" and _len_no_home(text, home) == helper_len, _len_no_home(text, home)
