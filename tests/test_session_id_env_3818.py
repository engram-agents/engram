"""#3818 item 1: the four session-id write sites read the harness's
CLAUDE_CODE_SESSION_ID (then CLAUDE_SESSION_ID, then ANTHROPIC_SESSION_ID).

With only CLAUDE_CODE_SESSION_ID set (what the Claude Code harness sets in the
MCP server's environment), the feeling-report context, engram_retract's
initiation_ref and engram_requote's by_session must all carry it.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_session_id_3818_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))
SRC_FILE = os.path.join(TEST_DIR, "src.md")
ARCHIVE_DIR = os.path.join(TEST_DIR, "evidence-archive")
SID = "11111111-2222-3333-4444-555555555555"


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    os.makedirs(TEST_DIR)
    os.environ["ENGRAM_EVIDENCE_ARCHIVE"] = ARCHIVE_DIR
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    with open(SRC_FILE, "w", encoding="utf-8") as f:
        f.write("the quick brown fox jumps over the lazy dog\nALL GREEN\n")
    return server


def only_harness_id(monkeypatch, value=SID):
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTHROPIC_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", value)


def _add_obs(server, quote="the quick brown fox"):
    payload = {
        "url": f"file://{SRC_FILE}", "title": "src", "quoted_text": quote,
        "interpretation": "interp", "claim": "claim text",
        "quote_type": "attributed_analysis",
    }
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(payload)))
    assert r.get("status") == "created", r
    return r["observation_id"]


def _meta(server, node_id):
    conn = server.core._get_db()
    try:
        return json.loads(conn.execute(
            "SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone()["metadata"])
    finally:
        conn.close()


def test_a_feeling_report_stores_ctx_session_id(monkeypatch):
    server = fresh_server()
    only_harness_id(monkeypatch)
    payload = {
        "reported_state": "A faint recognition that the work is going well.",
        "trigger": "Writing the session-id test.",
        "categorical_tag": "satisfaction",
    }
    r = json.loads(server.engram_report_feeling(payload_json=json.dumps(payload)))
    fl_id = r.get("feeling_id") or r.get("node_id")
    assert fl_id, r
    conn = server.core._get_db()
    try:
        row = conn.execute("SELECT ctx_session_id FROM nodes WHERE id = ?",
                           (fl_id,)).fetchone()
    finally:
        conn.close()
    assert row["ctx_session_id"] == SID


def test_b_retract_stores_initiation_ref(monkeypatch):
    server = fresh_server()
    only_harness_id(monkeypatch)
    ob_id = _add_obs(server)
    payload = {"node_id": ob_id, "error_type": "hallucinated_claim",
               "reason": "Claim isn't supported by the cited evidence.",
               "replacement_absent_because": "NONE_BECAUSE_UNKNOWN",
               "replacement_absent_note": "test fixture -- replacement decision not under test"}
    r = json.loads(server.engram_retract(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    assert _meta(server, ob_id).get("initiation_ref") == SID


def test_c_requote_records_by_session(monkeypatch):
    server = fresh_server()
    only_harness_id(monkeypatch)
    monkeypatch.setattr(server._observation_mod, "_quote_claim_similarity",
                        lambda quote, claim: (0.9 if quote == "ALL GREEN" else 0.5, None))
    ob_id = _add_obs(server)
    payload = {"node_id": ob_id, "new_quoted_text": "ALL GREEN", "reason": "tighten"}
    r = json.loads(server.engram_requote(payload_json=json.dumps(payload)))
    assert r.get("status") == "requoted", r
    assert _meta(server, ob_id)["quote_history"][-1]["by_session"] == SID


def test_d_helper_precedence_and_blank_rule(monkeypatch):
    server = fresh_server()
    f = server.core.harness_session_id
    for n in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID"):
        monkeypatch.delenv(n, raising=False)
    assert f() is None
    monkeypatch.setenv("ANTHROPIC_SESSION_ID", "anth")
    assert f() == "anth"
    monkeypatch.setenv("CLAUDE_SESSION_ID", "claude")
    assert f() == "claude"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "code")
    assert f() == "code"
    # empty / whitespace-only count as unset and fall through
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "")
    assert f() == "claude"
    monkeypatch.setenv("CLAUDE_SESSION_ID", "   ")
    assert f() == "anth"
    monkeypatch.setenv("ANTHROPIC_SESSION_ID", "\t")
    assert f() is None


def test_e_helper_env_names_match_engram_signature():
    fresh_server()
    import engram_core
    import engram_signature
    assert tuple(engram_core._HARNESS_SESSION_ENV) == tuple(engram_signature._SESSION_ENV)


def _stored_log_session_ids(server):
    import sqlite3
    conn = sqlite3.connect(str(server.core.DATA_DIR / "logs" / "index.db"))
    try:
        return [r[0] for r in conn.execute(
            "SELECT sessionId FROM events WHERE event_type = 'engram.tool.engram_call'")]
    finally:
        conn.close()


def test_f_log_event_source_key_stays_server_py(monkeypatch):
    """The log event's sessionId is the indexer's source key, never the real id."""
    server = fresh_server()
    only_harness_id(monkeypatch)
    from engram_log_indexer import Indexer
    logs_dir = server.core.DATA_DIR / "logs"
    Indexer.run_once(logs_dir=logs_dir)  # creates index.db
    server._log_engram_tool_event("engram_query", 5, "ok", {})
    assert _stored_log_session_ids(server) == ["server.py"]


def test_g_server_event_does_not_mask_later_hook_lines(monkeypatch):
    """Reviewer's case (#3818 round 1): a server log row with a later ts must
    not push the (session, level) high-water mark past a hook line indexed later."""
    server = fresh_server()
    only_harness_id(monkeypatch)
    from engram_log_indexer import Indexer
    logs_dir = server.core.DATA_DIR / "logs"
    sessions = logs_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)

    def line(uuid, ts):
        return json.dumps({"ts": ts, "sessionId": SID, "turn": 1, "uuid": uuid,
                           "parentUuid": None, "event_type": "engram.x.y",
                           "tool_use_id": None, "level": 1, "data": {}}) + "\n"

    hook_file = sessions / f"{SID}.l1.jsonl"
    hook_file.write_text(line("u-first", "2026-01-01T00:00:00.000Z"))
    Indexer.run_once(logs_dir=logs_dir)
    server._log_engram_tool_event("engram_query", 5, "ok", {})  # ts = now, later
    with open(hook_file, "a") as f:
        f.write(line("u-second", "2026-01-02T00:00:00.000Z"))
    Indexer.run_once(logs_dir=logs_dir)

    import sqlite3
    conn = sqlite3.connect(str(logs_dir / "index.db"))
    try:
        got = {r[0] for r in conn.execute("SELECT uuid FROM events WHERE sessionId = ?", (SID,))}
    finally:
        conn.close()
    assert got == {"u-first", "u-second"}


def test_harness_session_id_strips_whitespace_and_skips_blank(monkeypatch):
    """Whitespace around a value is stripped; a whitespace-only value counts as
    unset (falls through to the next name); all unset -> None."""
    fresh_server()
    import engram_core
    names = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID")
    for n in names:
        monkeypatch.delenv(n, raising=False)
    assert engram_core.harness_session_id() is None

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", " abc ")
    assert engram_core.harness_session_id() == "abc"

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "  \t ")
    monkeypatch.setenv("CLAUDE_SESSION_ID", " next ")
    assert engram_core.harness_session_id() == "next"

    monkeypatch.setenv("CLAUDE_SESSION_ID", "   ")
    monkeypatch.setenv("ANTHROPIC_SESSION_ID", "last")
    assert engram_core.harness_session_id() == "last"

    monkeypatch.setenv("ANTHROPIC_SESSION_ID", "  ")
    assert engram_core.harness_session_id() is None
