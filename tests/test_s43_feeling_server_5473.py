"""S-4.3 step 5 cells for `engram_report_feeling`, part 2 (#5473): what the agent sees from the server, flag ON against
flag OFF, and what happens to the nudge marker.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _owner_store import stamp_current_schema
from _s41_harness import (ABSENT, SRC, OpenSpy, asked_owner, cache_bytes, execute, ledger_rows, normalised, query,
                          served, store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, CITE_SENTENCE, FEELING, FL_FACTS_KEY,
                          FL_FINGERPRINT_KEYS, FL_ID, FL_PAYLOADS, FL_REFUSALS, FLAG_KEY, PARAM_BLOCK, PLANT,
                          SEARCH_TOOL, env, edges_from, fake_vector, fl_arm_marker, fl_full, fl_hedged, fl_marker,
                          fl_nodes, fl_plain, fl_vector_text, flag_row, sha, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [n for n, _ in FL_PAYLOADS]
REFUSAL_IDS = [r[0] for r in FL_REFUSALS]
SESSION_NAMES = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID")


def on_call(env, owner, text) -> str:
    """One flag-ON call that reached the owner as exactly one ping and one op."""
    owner.seen.clear()
    reply = env.call(FEELING, text)
    asked_owner(owner, FEELING)
    return reply


def off_arm(env, mp, payload_json, with_embedder=True, marker=False, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if marker:
        fl_arm_marker(env)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(FEELING, payload_json)
    return reply, store_rows(home), home, fake


def _source(env) -> list:
    return [r[0] for r in query(env.home, "SELECT nudge_source FROM nodes WHERE type = 'feeling_report' ORDER BY id")]


def _real_write(env, mp, before=None, after_late=None):
    """The server's write, with `before` run ahead of it and `after_late` run right after its callable."""
    real = env.ec.write

    def write(method, params, **kw):
        if before:
            before()
        late = kw.get("late_params")
        if late and after_late:
            def both():
                block = late()
                after_late()
                return block
            kw["late_params"] = both
        return real(method, params, **kw)

    mp.setattr(env.ec, "write", write)


def _refusing_body(env, mp):
    """The owner's body answers with a refusal and writes nothing."""
    mp.setattr(tool_writes(), "run_body",
               lambda tool, payload_json, finish=None, **kw: finish(json.dumps({"error": "cell refusal"})))


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(FEELING, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, FEELING) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


# --- old path and new path end equal (F1) -----------------------------------------------------------------------


@pytest.mark.parametrize("marker", [False, True], ids=["voluntary", "nudged"])
@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_f1_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind, marker):
    """Equal replies (key order included), stores (the row, the edges, the history row), vector mirror, cache files
    and marker. Named difference: the ledger table. Wrong builds: the flag branch missing in the wrapper; another
    anchor, edge or history row on the owner path; the marker left or a source lost."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder",
                                                     marker=marker, fail=fail)
        off_vec = vec_rows(env, json.loads(off)[FL_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        if marker:
            fl_arm_marker(env)
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert json.loads(on)["nudge_source"] == ("post_compact" if marker else "voluntary"), on
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[FL_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    assert not (home / "feeling-nudge-active.json").exists()
    [(_node_id, _claim, stored)] = fl_nodes(env)
    assert (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(fl_vector_text(payload(env.ids)))
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


_OWNER_CHILD = """
import sys, time
sys.path.insert(0, sys.argv[1])
import engramd_owner as eo
owner = eo.EngramdOwner(sys.argv[2])
owner.start(install_signal_handlers=False)
print("ready", flush=True)
time.sleep(120)
"""


def _project(base, name) -> "tuple":
    """A git folder with a CLAUDE.md and a SKILL.md: (folder, the sha of each)."""
    folder = base / name
    folder.mkdir(exist_ok=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=cell", "-c", "user.email=cell@example.com",
                               *args], check=True, capture_output=True, text=True).stdout.strip()

    if not (folder / ".git").exists():
        git("init", "-q")
        (folder / "CLAUDE.md").write_text(f"{name} rules\n", encoding="utf-8")
        (folder / "SKILL.md").write_text(f"{name} skill\n", encoding="utf-8")
        git("add", "CLAUDE.md", "SKILL.md")
        git("commit", "-q", "-m", "cell")
    return folder, git("rev-parse", "HEAD:CLAUDE.md"), git("rev-parse", "HEAD:SKILL.md")


def test_f1_an_owner_in_another_folder_and_session_leaves_no_value_of_its_own(env, monkeypatch):
    """Wrong build: the body reads its own process."""
    mine, claude_sha, skill_sha = _project(env.base, "server-project")
    theirs, other_claude, other_skill = _project(env.base, "owner-project")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(mine))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cell-server-session")
    env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    stamp_current_schema(env.home / "knowledge.db")  # #3753
    child_env = dict(os.environ, ENGRAM_HOME=str(env.home), CLAUDE_PROJECT_DIR=str(theirs),
                     CLAUDE_CODE_SESSION_ID="cell-owner-session")
    proc = subprocess.Popen([sys.executable, "-c", _OWNER_CHILD, str(SRC), str(env.home)], env=child_env,
                            cwd=str(theirs), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        reply = json.loads(env.call(FEELING, env.text(fl_plain)))
    finally:
        proc.kill()
        proc.wait(timeout=20)
    assert reply["status"] == "created", reply
    assert len(ledger_rows(env.home, FEELING)) == 1, "the owner did not do the write"
    [row] = query(env.home, "SELECT ctx_claude_md_sha, ctx_skill_md_sha, ctx_session_id FROM nodes "
                            "WHERE type = 'feeling_report'")
    assert row == (claude_sha, skill_sha, "cell-server-session"), row
    said = json.dumps(reply)
    for value in (other_claude, other_skill, "cell-owner-session"):
        assert value not in said and value not in row, value


def test_f15_no_session_id_and_no_git_folder_give_nulls_on_and_off(env, monkeypatch):
    """Wrong build: a block the owner refuses when the server has nothing to say."""
    plain_folder = env.base / "no-git"
    plain_folder.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(plain_folder))
    for name in SESSION_NAMES:
        monkeypatch.delenv(name, raising=False)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, env.text(fl_plain))
    with env.on() as o:
        home = env.home
        env.embedder(monkeypatch)
        on = on_call(env, o, env.text(fl_plain))
    assert normalised(on, home) == normalised(off, off_home) and store_rows(home) == off_store
    print_ = json.loads(on)["context_fingerprint"]
    assert [print_[k] for k in ("ctx_claude_md_sha", "ctx_skill_md_sha", "ctx_session_id",
                                "ctx_had_prior_summary")] == [None] * 4, print_


ODD_FACTS = [("session_long", "ctx_session_id", "SENTINEL" * 40), ("session_newline", "ctx_session_id", "SENTINEL\n"),
             ("session_number", "ctx_session_id", 5), ("turn_text", "ctx_turn", "SENTINEL"),
             ("turn_negative", "ctx_turn", -1), ("turn_float", "ctx_turn", 3.5), ("turn_bool", "ctx_turn", True),
             ("sha_word", "ctx_claude_md_sha", "SENTINEL"), ("prior_number", "ctx_had_prior_summary", 1)]


@pytest.mark.parametrize("key,value", [o[1:] for o in ODD_FACTS], ids=[o[0] for o in ODD_FACTS])
def test_a_fact_the_block_cannot_hold_is_sent_as_null_and_the_report_is_created(env, monkeypatch, caplog, key, value):
    """The function that captures the facts is patched here, so the cell shows the server's filter and not what a real
    source can hold (the two cells below put the odd value there). The direct path stores such a captured value, so the
    owner path must not refuse the report for it: every report of that server would fail. Named difference: that one
    field is null. Wrong builds: the value sent as it is; the whole fingerprint dropped for one odd field; the value
    written to the log."""
    module = sys.modules["engram_tasks"]
    real = module._capture_feeling_context
    good = {"ctx_claude_md_sha": "a" * 40, "ctx_skill_md_sha": "dirty", "ctx_turn": real()["ctx_turn"],
            "ctx_session_id": "cell-session", "ctx_had_prior_summary": True}
    monkeypatch.setattr(module, "_capture_feeling_context", lambda: {**good, key: value})
    with monkeypatch.context() as m:
        off = json.loads(off_arm(env, m, env.text(fl_plain), marker=True)[0])
    assert off["status"] == "created" and off["context_fingerprint"] == {**good, key: value}, off
    with env.on() as o:
        env.embedder(monkeypatch)
        fl_arm_marker(env)
        with caplog.at_level("WARNING"):
            on = json.loads(on_call(env, o, env.text(fl_plain)))
        assert on["status"] == "created" and on["nudge_source"] == "post_compact", on
        assert on["context_fingerprint"] == {**good, key: None}, on
        assert query(env.home, f"SELECT {key} FROM nodes WHERE type = 'feeling_report'") == [(None,)]
        assert not fl_marker(env).exists()
    said = " ".join(r.getMessage() for r in caplog.records)
    assert key in said and "SENTINEL" not in said, said


@pytest.mark.parametrize("key,value", [("ctx_session_id", "SENTINEL\udcff"), ("ctx_turn", 2 ** 63)],
                         ids=["session_half_a_character", "turn_over_the_column"])
def test_a_fact_the_store_cannot_hold_is_sent_as_null_and_the_report_is_created(env, monkeypatch, key, value):
    """Only the captured fact is odd here; for a turn over the column in config.json itself see the next cell. Wrong
    build: a value that passes the block's check and then fails the insert, so the whole report is lost."""
    module = sys.modules["engram_tasks"]
    good = {**module._capture_feeling_context(), "ctx_session_id": "cell-session"}
    monkeypatch.setattr(module, "_capture_feeling_context", lambda: {**good, key: value})
    with env.on() as o:
        env.embedder(monkeypatch)
        on = json.loads(on_call(env, o, env.text(fl_plain)))
    assert on["status"] == "created" and on["context_fingerprint"] == {**good, key: None}, on


def _feeling_or_none(env, turn):
    """The report's reply with `turn` in the real config.json, or None if the call created nothing. The body reads the
    turn there too, so a turn it cannot use fails the direct call with an exception and the owner's with a refusal."""
    path = env.home / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config.setdefault("memory", {})["current_turn"] = turn
    path.write_text(json.dumps(config), encoding="utf-8")
    try:
        reply = json.loads(env.call(FEELING, env.text(fl_plain)))
    except (TypeError, OverflowError):
        reply = {}
    assert len(fl_nodes(env)) == (reply.get("status") == "created"), reply
    return reply if reply.get("status") == "created" else None


@pytest.mark.parametrize("turn,created", [(-1, True), (3.5, True), (True, True), ("3", False), (None, False),
                                          (2 ** 63, False)],
                         ids=["negative", "fraction", "bool", "text", "null", "over_the_column"])
def test_an_odd_turn_in_config_json_creates_the_report_on_both_paths_or_on_neither(env, monkeypatch, turn, created):
    """The odd turn is where the real one lives, so each reader of it sees it. Named difference: a report that is
    created has a null turn under the owner. Wrong builds: a turn the direct path takes and the owner path refuses; a
    refused report that left a node."""
    with monkeypatch.context() as m:
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(m)
        off = _feeling_or_none(env, turn)
    with env.on() as o:
        env.embedder(monkeypatch)
        o.seen.clear()
        on = _feeling_or_none(env, turn)
        asked_owner(o, FEELING)
    assert (off is not None, on is not None) == (created, created), (off, on)
    if created:
        assert off["context_fingerprint"]["ctx_turn"] == turn and on["context_fingerprint"]["ctx_turn"] is None


@pytest.mark.parametrize("value,off_creates", [("S" * 257, True), ("first\nsecond", True), ("half\udcff", False)],
                         ids=["long", "newline_inside", "half_a_character"])
def test_an_odd_session_id_in_the_environment_does_not_cost_the_report_under_the_owner(env, monkeypatch, value,
                                                                                       off_creates):
    """The odd session id is in the environment variable the server reads. Named differences: null under the owner; and
    the direct path fails on half a character, which the store cannot hold."""
    monkeypatch.setenv(SESSION_NAMES[0], value)
    with monkeypatch.context() as m:
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(m)
        try:
            off = json.loads(env.call(FEELING, env.text(fl_plain)))
        except UnicodeEncodeError:
            off = {}
        assert (off.get("status") == "created") == off_creates == bool(fl_nodes(env)), off
    if off_creates:
        assert off["context_fingerprint"]["ctx_session_id"] == value, off
    with env.on() as o:
        env.embedder(monkeypatch)
        on = json.loads(on_call(env, o, env.text(fl_plain)))
    assert on["status"] == "created" and on["context_fingerprint"]["ctx_session_id"] is None, on


@pytest.mark.parametrize("name,payload,error", FL_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_is_the_same_on_and_off_and_takes_no_marker(env, monkeypatch, name, payload, error):
    """Wrong builds: the server answering a refusal in other words; embedding a call it can tell the body refuses;
    the marker taken before the fields are checked."""
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, _off_home, _fake = off_arm(env, m, text)
    with env.on() as o:
        raw = fl_arm_marker(env)
        inode = fl_marker(env).stat().st_ino
        fake = env.embedder(monkeypatch)
        store = store_rows(env.home)
        on = on_call(env, o, text)
        assert on == off == json.dumps(error(env.ids))
        assert store_rows(env.home) == store and ledger_rows(env.home, FEELING) == []
        assert fl_marker(env).read_bytes() == raw and fl_marker(env).stat().st_ino == inode
    assert fake.embeds == [], fake.embeds


def test_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch):
    env.embedder(monkeypatch)
    text = json.dumps({**fl_plain(env.ids), "nudge_source": "post_compact"})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(FEELING, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(FEELING, text) == off
        assert FEELING not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, FEELING) == []
        on_call(env, o, env.text(fl_plain))  # the flag is honoured at all


# --- what the server sends --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_the_vector_and_its_own_facts(env, monkeypatch, name, payload):
    """Wrong builds: the claim with its hedge embedded; a marker's source read before the owner is up; a fact
    missing from the block."""
    fake = env.embedder(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cell-sent-session")
    text = env.text(payload)
    wanted = fl_vector_text(payload(env.ids))
    with env.on() as o:
        ids = []
        for source in ("post_compact", "voluntary"):
            if source != "voluntary":
                fl_arm_marker(env, source)
            reply = json.loads(on_call(env, o, text))
            assert reply["status"] == "created", reply
            sent = o.seen[-1][1]
            assert set(sent) == {"payload_json", "request_id", PARAM_BLOCK, FL_FACTS_KEY}, sorted(sent)
            assert sent["payload_json"] == text
            block = sent[PARAM_BLOCK]
            assert set(block) == {BLOCK_VECTOR, BLOCK_SHA, BLOCK_EPOCH}, sorted(block)
            assert block[BLOCK_SHA] == sha(wanted) and block[BLOCK_VECTOR] == fake_vector(wanted)
            facts = sent[FL_FACTS_KEY]
            assert set(facts) == {"nudge_source", *FL_FINGERPRINT_KEYS}, facts
            assert facts["nudge_source"] == source and facts["ctx_session_id"] == "cell-sent-session", facts
            assert facts["ctx_turn"] == env.core._get_current_turn(), facts
            ids.append(sent["request_id"])
    assert ids[0] != ids[1], ids
    assert [t for t, _ in fake.embeds] == [wanted, wanted]


def test_the_server_says_skipped_when_it_has_no_embedder(env):
    with env.on() as o:
        on_call(env, o, env.text(fl_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_no_git_runs_while_the_connection_is_open(env, monkeypatch):
    """Wrong build: the fingerprint taken in the callable."""
    env.embedder(monkeypatch)
    log: list = []
    real_sha, real_write = env.core._git_sha_for_file, env.ec.write

    def sha_spy(path):
        log.append("git")
        return real_sha(path)

    def write(method, params, **kw):
        log.append("write-begins")
        try:
            return real_write(method, params, **kw)
        finally:
            log.append("write-ends")

    with env.on() as o:
        monkeypatch.setattr(env.core, "_git_sha_for_file", sha_spy)
        monkeypatch.setattr(env.ec, "write", write)
        on_call(env, o, env.text(fl_plain))
    assert log == ["git", "git", "write-begins", "write-ends"], log


# --- the marker (F2 to F7) --------------------------------------------------------------------------------------


def test_f2_owner_down_leaves_the_marker_byte_for_byte(env, monkeypatch):
    """Wrong build: the marker taken before the ping."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    raw = fl_arm_marker(env)
    inode = fl_marker(env).stat().st_ino
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(FEELING, env.text(fl_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable" and FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches
    assert fl_marker(env).read_bytes() == raw and fl_marker(env).stat().st_ino == inode


def _refused_busy(env, o, mp):
    o._owner_lock.acquire()
    return o._owner_lock.release


def _refused_body(env, o, mp):
    _refusing_body(env, mp)


def _refused_rolled_back(env, o, mp):
    def rolled_back(tool, payload_json, finish=None, **kw):
        conn = env.core._get_db()
        conn.rollback()
        return finish(json.dumps({"error": "cell rolled back"}))

    mp.setattr(tool_writes(), "run_body", rolled_back)


def _refused_write_failed(env, o, mp):
    execute(env.home, "CREATE TRIGGER cell_block_node BEFORE INSERT ON nodes WHEN NEW.type = 'feeling_report' "
                      "BEGIN SELECT RAISE(ABORT, 'cell'); END")


def _refused_vector(env, o, mp):
    real = env.core.prepare_write_embedding
    mp.setattr(env.core, "prepare_write_embedding", lambda text, row_text=None: real("another text"))


def _refused_late(env, o, mp):
    real = env.core._take_feeling_nudge

    def take():
        source, raw = real()
        return (b"not serialisable" if source else source), raw

    mp.setattr(env.core, "_take_feeling_nudge", take)


REFUSED = [("busy", _refused_busy), ("body_refusal", _refused_body), ("rolled_back", _refused_rolled_back),
           ("write_failed", _refused_write_failed), ("vector_of_another_text", _refused_vector),
           ("late_part_not_sendable", _refused_late)]


@pytest.mark.parametrize("make", [m for _, m in REFUSED], ids=[n for n, _ in REFUSED])
def test_f3_a_definitely_refused_call_puts_the_marker_back_byte_for_byte(env, monkeypatch, make):
    """Wrong builds: not put back; put back as a new marker with a new turn."""
    env.embedder(monkeypatch)
    with env.on() as o:
        raw = fl_arm_marker(env)
        store = store_rows(env.home)
        with monkeypatch.context() as m:
            undo = make(env, o, m)
            try:
                reply = env.call(FEELING, env.text(fl_full))
            finally:
                if undo:
                    undo()
        assert '"created"' not in reply, reply
        assert fl_marker(env).read_bytes() == raw, reply
        assert sorted(p.name for p in env.home.glob("feeling-nudge*")) == ["feeling-nudge-active.json"]
        if make is _refused_write_failed:
            execute(env.home, "DROP TRIGGER cell_block_node")
        assert store_rows(env.home) == store
        assert json.loads(env.call(FEELING, env.text(fl_full)))["nudge_source"] == "post_compact"


def _unknown_internal(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Rejected("internal_error", "cell", "cell", request_id=rid))


def _written_unverified_reason(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Rejected("readback_mismatch", "cell", "cell", request_id=rid,
                                                  commit="committed_unverified"))


def _written_unbuildable(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Rejected("committed_reply_unbuildable", "cell", "cell", request_id=rid,
                                                  commit="committed"))


def _written_internal(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Rejected("internal_error", "cell", "cell", request_id=rid,
                                                  commit="committed"))


def _written_indeterminate(env, o, mp):
    mp.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")


def _unknown_protocol_shape(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Ok(result={"banner": False}, request_id=rid))


def _unknown_no_verdict_key(env, o, mp):
    _answers(env, mp, lambda rid: env.ec.Ok(result={"reply": '{"error": "cell"}', "banner": False}, request_id=rid))


def _unknown_type(env, o, mp):
    _answers(env, mp, lambda rid: object())


def _unknown_raised(env, o, mp):
    def boom(rid):
        raise RuntimeError("cell")

    _answers(env, mp, boom)


def _unknown_both_lost(env, o, mp):
    _answers(env, mp, _lost(env, o), _lost(env, o))


def _unknown_resend_refused(env, o, mp):
    _answers(env, mp, _lost(env, o),
             lambda rid: env.ec.Rejected("busy", "cell", "cell", request_id=rid))


def _unknown_resend_refused_by_body(env, o, mp):
    _answers(env, mp, _lost(env, o),
             lambda rid: env.ec.Ok(result={"reply": '{"error": "cell"}', "verdict": None, "banner": False},
                                   request_id=rid))


NOT_PUT_BACK = [("internal_error", _unknown_internal), ("readback_mismatch", _written_unverified_reason),
                ("reply_unbuildable", _written_unbuildable), ("committed_internal", _written_internal),
                ("verdict_indeterminate", _written_indeterminate), ("ok_without_a_reply", _unknown_protocol_shape),
                ("ok_without_a_verdict_key", _unknown_no_verdict_key),
                ("unknown_answer_type", _unknown_type), ("client_raised", _unknown_raised),
                ("both_answers_lost", _unknown_both_lost), ("resend_refused", _unknown_resend_refused),
                ("resend_refused_by_body", _unknown_resend_refused_by_body)]


@pytest.mark.parametrize("make", [m for _, m in NOT_PUT_BACK], ids=[n for n, _ in NOT_PUT_BACK])
def test_a_written_or_unknown_outcome_never_puts_the_marker_back(env, monkeypatch, make):
    """Here the write did commit (only the answer is replaced), so a marker put back would be used twice. Wrong
    build: put back on every failure."""
    env.embedder(monkeypatch)
    with env.on() as o:
        fl_arm_marker(env)
        make(env, o, monkeypatch)
        env.call(FEELING, env.text(fl_full))
        assert _source(env) == ["post_compact"], _source(env)
        assert not fl_marker(env).exists()


def test_f4_a_newer_marker_that_appears_during_a_refused_call_stays(env, monkeypatch):
    """Wrong build: the taken one put back over it."""
    env.embedder(monkeypatch)
    with env.on() as o:
        fl_arm_marker(env)
        newer: list = []
        _refusing_body(env, monkeypatch)
        _real_write(env, monkeypatch, after_late=lambda: newer.append(fl_arm_marker(env, "dream_review", 0)))
        reply = env.call(FEELING, env.text(fl_full))
        assert '"created"' not in reply and newer, reply
        assert fl_marker(env).read_bytes() == newer[0]
        assert sorted(p.name for p in env.home.glob("feeling-nudge*")) == ["feeling-nudge-active.json"]


@pytest.mark.parametrize("newer_appears", [False, True], ids=["alone", "newer_marker_appears"])
def test_f5_a_lost_answer_is_resent_with_the_marker_already_taken(env, monkeypatch, newer_appears):
    """One node with the first marker's source, the same reply, and no second look for a marker. Wrong builds: a
    fresh id or block on the resend; the resend taking a marker."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, env.text(fl_full), marker=True)
    with env.on() as o:
        fl_arm_marker(env)
        newer: list = []
        takes: list = []
        real_take = env.core._take_feeling_nudge

        def take():
            takes.append(1)
            return real_take()

        monkeypatch.setattr(env.core, "_take_feeling_nudge", take)
        if newer_appears:
            real = env.ec.write

            def write(method, params, **kw):
                if newer_appears and takes and not newer:  # ahead of the resend
                    newer.append(fl_arm_marker(env, "dream_review", 0))
                return real(method, params, **kw)

            monkeypatch.setattr(env.ec, "write", write)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = env.call(FEELING, env.text(fl_full))
        ops = [p for method, p in o.seen if method == FEELING]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert takes == [1], takes
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and _source(env) == ["post_compact"]
    assert len(ledger_rows(home, FEELING)) == 1
    if newer_appears:
        assert fl_marker(env).read_bytes() == newer[0]
    else:
        assert not fl_marker(env).exists()


def test_a_first_send_that_never_connected_takes_nothing_and_sends_no_resend(env, monkeypatch):
    """Nothing went out, so there is no block to send again and nothing to learn. Wrong build: a resend with no
    block, which the owner refuses."""
    env.embedder(monkeypatch)
    calls: list = []
    with env.on() as o:
        raw = fl_arm_marker(env)

        def write(method, params, **kw):
            calls.append(method)
            return _lost(env, o)(kw.get("request_id"))

        monkeypatch.setattr(env.ec, "write", write)
        reply = json.loads(env.call(FEELING, env.text(fl_full)))
    assert calls == [FEELING] and reply["status"] == "unavailable", (calls, reply)
    assert "outcome is unknown" not in reply["error"], reply
    assert fl_marker(env).read_bytes() == raw and fl_nodes(env) == []


def test_f6_two_reports_at_once_share_one_marker(env, monkeypatch):
    """Exactly one has its source. Wrong build: read then delete."""
    env.embedder(monkeypatch)
    with env.on() as o:
        fl_arm_marker(env)
        barrier = threading.Barrier(2, timeout=20)
        _real_write(env, monkeypatch, before=barrier.wait)
        replies: list = []
        threads = [threading.Thread(target=lambda: replies.append(env.call(FEELING, env.text(fl_plain))))
                   for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        sources = sorted(json.loads(r)["nudge_source"] for r in replies)
    assert sources == ["post_compact", "voluntary"], sources
    assert sorted(_source(env)) == sources and not fl_marker(env).exists()


def _expired(env):
    fl_arm_marker(env, age=6)


def _corrupt(env):
    fl_arm_marker(env, raw=b"{bad")


def _no_object(env):
    fl_arm_marker(env, raw=b"[]")


def _unknown_source(env):
    fl_arm_marker(env, "stop_hook")


@pytest.mark.parametrize("refused", [False, True], ids=["created", "refused"])
@pytest.mark.parametrize("arm", [_expired, _corrupt, _no_object, _unknown_source],
                         ids=["expired", "corrupt", "no_object", "unknown_source"])
def test_f7_a_marker_that_counts_as_none_is_removed_and_never_put_back(env, monkeypatch, arm, refused):
    env.embedder(monkeypatch)
    with env.on() as o:
        arm(env)
        if refused:
            _refusing_body(env, monkeypatch)
        o.seen.clear()
        reply = json.loads(env.call(FEELING, env.text(fl_plain)))
        asked_owner(o, FEELING)
    assert sorted(p.name for p in env.home.glob("feeling-nudge*")) == []
    assert reply.get("nudge_source", "voluntary") == "voluntary", reply


# --- intensity and the embed rule (F12 to F14) ------------------------------------------------------------------

F12 = [("absent", None), ("minus_one", -1.0), ("zero", 0), ("one", 1), ("above", 1.01), ("text", "0.5"),
       ("word", "x"), ("true", True), ("null", None), ("nan", float("nan")), ("list", [1]), ("minus_text", "-1.0")]


@pytest.mark.parametrize("name,value", F12, ids=[n for n, _ in F12])
def test_f12_every_intensity_gives_the_same_reply_on_and_off(env, monkeypatch, name, value):
    payload = fl_plain(env.ids) if name == "absent" else {**fl_plain(env.ids), "intensity_hint": value}
    text = json.dumps(payload)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, text)
    with env.on() as o:
        home = env.home
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store


F13_FIELDS = ("reported_state", "trigger", "categorical_tag", "intensity_hint", "context_ids")
F13_VALUES = [("null", None), ("empty", ""), ("blank", "  "), ("five", 5), ("zero", 0), ("true", True),
              ("list", ["x"]), ("dict", {"a": 1})]


def _f13_outcome(env, mp, fake, takes, text) -> dict:
    try:
        reply, raised = normalised(env.call(FEELING, text), env.home), None
    except Exception as exc:  # noqa: BLE001 -- the direct path raises for some values
        reply, raised = None, type(exc).__name__
    return {"reply": reply, "raised": raised, "embeds": [t for t, _ in fake.embeds], "taken": bool(takes),
            "nodes": [stored is None for _id, _claim, stored in fl_nodes(env)]}


def _spy_takes(env, mp) -> list:
    takes: list = []
    real = env.core._take_feeling_nudge

    def take():
        takes.append(1)
        return real()

    mp.setattr(env.core, "_take_feeling_nudge", take)
    return takes


@pytest.mark.parametrize("value", [v for _, v in F13_VALUES], ids=[n for n, _ in F13_VALUES])
@pytest.mark.parametrize("field", F13_FIELDS)
def test_f13_every_field_with_every_odd_value_embeds_takes_and_creates_as_the_direct_path(env, monkeypatch, field,
                                                                                         value):
    """Wrong builds: an embed condition stricter than the body; a marker taken for a call the body refuses; a node
    created where the direct path raises."""
    text = json.dumps({**fl_full(env.ids), field: value})
    env.arm()
    env.set_flag(ABSENT)
    with monkeypatch.context() as m:
        raw = fl_arm_marker(env)
        fake = env.embedder(m)
        off = _f13_outcome(env, m, fake, _spy_takes(env, m), text)
    with env.on() as o:
        raw = fl_arm_marker(env)
        store = store_rows(env.home)
        with monkeypatch.context() as m:
            fake = env.embedder(m)
            takes = _spy_takes(env, m)
            o.seen.clear()
            on = _f13_outcome(env, m, fake, takes, text)
        asked_owner(o, FEELING)
        assert on["raised"] is None, on  # the server answers, whatever the body does
        assert on["taken"] == off["taken"], (off, on)
        if off["nodes"]:
            assert on == off, (off, on)
            assert off["nodes"] == [False] and len(off["embeds"]) == 1, off
            return
        assert on["nodes"] == [], (off, on)
        assert store_rows(env.home) == store and ledger_rows(env.home, FEELING) == []
        # nothing was written, so the marker is there, whether it was never taken or was put back
        assert fl_marker(env).read_bytes() == raw, (off, on)
        if off["raised"]:
            assert json.loads(on["reply"])["status"] == "rejected", on
        else:
            assert on["reply"] == off["reply"] and on["embeds"] == [], (off, on)


def test_f14_a_state_that_begins_with_the_hedge_has_the_same_vector_text_on_and_off(env, monkeypatch):
    """Wrong build: the server embeds the state as typed, or takes the hedge off twice."""
    text = env.text(fl_hedged)
    with monkeypatch.context() as m:
        _off, off_store, off_home, off_fake = off_arm(env, m, text)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        on_call(env, o, text)
        assert store_rows(env.home) == off_store
    wanted = fl_hedged(env.ids)["reported_state"]
    assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds] == [wanted]
    assert wanted.startswith("I reported feeling: ")


def test_f11_context_ids_give_the_same_list_on_off_and_on_a_replay(env, monkeypatch):
    with monkeypatch.context() as m:
        off, _store, off_home, _fake = off_arm(env, m, env.text(fl_full))
    with env.on() as o, env.pinned_request_id("cell-f11"):
        home = env.home
        env.embedder(monkeypatch)
        fresh = on_call(env, o, env.text(fl_full))
        execute(home, "UPDATE nodes SET is_current = 0, status = 'superseded' WHERE id = ?", (env.ids["o0"],))
        replay = on_call(env, o, env.text(fl_full))
    assert replay == fresh and normalised(fresh, home) == normalised(off, off_home)
    assert json.loads(fresh)["context_nodes"] == [env.ids["o0"], env.ids["o1"]]


# --- the other shared cells -------------------------------------------------------------------------------------


def test_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    module = sys.modules["engram_tasks"]
    real, threads = module._report_feeling_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(module, "_report_feeling_impl", spy)
    monkeypatch.setattr(env.srv, "_report_feeling_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(FEELING, env.text(fl_full))
    with env.on() as o:
        on_call(env, o, env.text(fl_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


def test_a_second_call_of_the_same_id_creates_nothing_and_gives_the_first_answer(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        first = on_call(env, o, env.text(fl_full))
        store = store_rows(env.home)
        second = on_call(env, o, env.text(fl_full))
    assert second == first and store_rows(env.home) == store
    assert len(fl_nodes(env)) == 1 and len(ledger_rows(env.home, FEELING)) == 1


def test_an_unverified_create_names_the_created_id(env, monkeypatch):
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(fl_full)))
    [(node_id, _claim, _emb)] = fl_nodes(env)
    assert reply["status"] == "durability_indeterminate" and reply[FL_ID] == node_id, reply
    assert reply["attempted"] == {"reported_state": fl_full(env.ids)["reported_state"]}, reply
    assert CITE_SENTENCE in reply["error"] and tool_writes().READ_TOOLS[FEELING] in reply["error"], reply


def test_an_unknown_outcome_names_the_search_with_the_right_text_field(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(FEELING, env.text(fl_plain)))
        assert FEELING in served(o), served(o)
    assert reply["status"] == "unavailable" and FL_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "reported_state text" in said, said
    assert len(fl_nodes(env)) == 1


def test_the_server_opens_the_store_zero_times(env, monkeypatch):
    text = env.text(fl_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(FEELING, text)  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(FEELING, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o:
        env.embedder(monkeypatch)
        fl_arm_marker(env)
        spy.records.clear()
        on_call(env, o, text)
    assert spy.records == [], spy.records
    assert edges_from(env.home, fl_nodes(env)[0][0])
