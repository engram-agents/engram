"""`_report_feeling_impl(server_facts=...)` (#5473, part of #2652): with the block given the body takes the nudge
source and the context fingerprint from it and reads no environment, no git and no marker. Inside an owner write
the block is required: the owner's own environment must never be stored.
"""
from __future__ import annotations

import json

import pytest

from test_feeling import fresh_client

FACTS = {"nudge_source": "dream_review", "ctx_claude_md_sha": "a" * 40, "ctx_skill_md_sha": "dirty",
         "ctx_turn": 7, "ctx_session_id": "cell-session", "ctx_had_prior_summary": False}


def _arm(server):
    raw = json.dumps({"source": "post_compact", "fired_at_turn": server._get_current_turn(), "ttl_turns": 5})
    server.core.FEELING_NUDGE_MARKER.write_text(raw, encoding="utf-8")


def _traps(server, monkeypatch):
    def trap(*a, **k):
        raise AssertionError("the body read its own process")

    for name in ("harness_session_id", "_git_sha_for_file", "_read_and_clear_feeling_nudge",
                 "_take_feeling_nudge"):
        monkeypatch.setattr(server.core, name, trap)


def test_with_the_block_the_row_and_the_reply_hold_it_and_the_marker_stays(monkeypatch):
    client, server = fresh_client()
    import engram_tasks
    _arm(server)
    _traps(server, monkeypatch)
    reply = json.loads(engram_tasks._report_feeling_impl("state", "trigger", server_facts=dict(FACTS)))
    assert reply["status"] == "created", reply
    assert reply["nudge_source"] == "dream_review"
    assert list(reply["context_fingerprint"].items()) == [(k, v) for k, v in FACTS.items() if k != "nudge_source"]
    conn = server.core._get_db()
    try:
        row = conn.execute(
            "SELECT nudge_source, ctx_claude_md_sha, ctx_skill_md_sha, ctx_turn, ctx_session_id, "
            "ctx_had_prior_summary FROM nodes WHERE id = ?", (reply["feeling_id"],)).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("dream_review", "a" * 40, "dirty", 7, "cell-session", 0)
    assert server.core.FEELING_NUDGE_MARKER.exists()


def test_an_owner_write_without_the_block_is_an_error_and_takes_nothing(monkeypatch):
    client, server = fresh_client()
    import engram_tasks
    _arm(server)
    _traps(server, monkeypatch)
    with server.core.owner_write(), pytest.raises(RuntimeError):
        engram_tasks._report_feeling_impl("state", "trigger")
    assert server.core.FEELING_NUDGE_MARKER.exists()


def test_without_the_block_the_body_reads_as_today(monkeypatch):
    client, server = fresh_client()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cell-env-session")
    _arm(server)
    reply = client.call("engram_report_feeling", {"reported_state": "s", "trigger": "t"})
    assert reply["nudge_source"] == "post_compact", reply
    assert reply["context_fingerprint"]["ctx_session_id"] == "cell-env-session", reply
    assert not server.core.FEELING_NUDGE_MARKER.exists()


@pytest.mark.parametrize("turn,ok", [(0, True), (2 ** 63 - 1, True), (2 ** 63, False), (-1, False)])
def test_the_block_takes_each_turn_a_column_holds(turn, ok):
    """Wrong build: a smaller limit, which turns a good turn into null."""
    import engram_tool_writes
    assert engram_tool_writes.server_facts_ok({**FACTS, "ctx_turn": turn}) is ok
