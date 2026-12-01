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
