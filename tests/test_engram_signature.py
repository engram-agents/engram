"""Contract tests for the lineage-transparent signature (engram-alpha#3450).

Written BEFORE the implementation (contract-first, CLAUDE.md).  The contract:
one function ``engram_signature.build_signature`` shared by the ``engram_sign``
MCP tool and ``tools/engram-sign.py``; refuse-and-say-so on ANY unreadable
field (never a placeholder); read-only; no network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

import engram_core  # noqa: E402
import engram_signature as sig  # noqa: E402

CLI = REPO_ROOT / "src" / "engram" / "tools" / "engram-sign.py"

VERSION = "0.5.2-dev.20261004230859.dc232478d"
HAPPY_LINE = (
    f"\U0001fa90 Kepler Somnium · Fable 5.1 (claude-fable-5-1) · "
    f"ENGRAM {VERSION} · Lei Shi's agent · engram-agents.org"
)
ID_ONLY_LINE = (
    f"\U0001fa90 Kepler Somnium · claude-fable-5-1 · "
    f"ENGRAM {VERSION} · Lei Shi's agent · engram-agents.org"
)

CONFIG = {
    "signature_emoji": "\U0001fa90",
    "display_name": "Kepler Somnium",
    "primary_user": "Lei Shi",
    "self_lineage": "anthropic:fable",
}


def _model_row(model_id="claude-fable-5-1", name="Fable 5.1"):
    return {"attachment": {"type": "model", "identity": {
        "modelId": model_id, "marketingName": name,
        "knowledgeCutoff": "June 2026"}}}


def _asst_row(model_id="claude-fable-5-1"):
    return {"type": "assistant", "message": {"model": model_id, "content": []}}


def _write_jsonl(path: Path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


_SID_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
            "ANTHROPIC_SESSION_ID")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _SID_ENV + ("CLAUDE_PLUGIN_ROOT",):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def env(tmp_path):
    """A complete valid fixture: data_dir, plugin_root, transcript."""
    data = tmp_path / "data"
    (data / "sessions").mkdir(parents=True)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "plugin.json").write_text(json.dumps({"version": VERSION}))
    (plugin / "server.py").write_text("")
    tr = tmp_path / "t.jsonl"
    _write_jsonl(tr, [
        {"type": "user", "message": {"content": "hi"}},
        _asst_row(),
        _model_row(),
        _asst_row(),
    ])
    (data / "config.json").write_text(json.dumps(CONFIG))
    marker = {"session_id": "s1", "transcript_path": str(tr),
              "session_started_at": "2026-10-06T12:15:02.867379+00:00"}
    (data / "sessions" / "s1.json").write_text(json.dumps(marker))
    return type("Env", (), dict(data=data, plugin=plugin, transcript=tr,
                                tmp=tmp_path))


def _set_config(env, **overrides):
    cfg = dict(CONFIG)
    for k, v in overrides.items():
        if v is _DEL:
            cfg.pop(k, None)
        else:
            cfg[k] = v
    (env.data / "config.json").write_text(json.dumps(cfg))


_DEL = object()


def _build(env, **kw):
    # There is no marker-guessing fallback: every call names its session.
    # Default to the fixture's "s1"; pass session_id=None to test resolution.
    kw.setdefault("session_id", "s1")
    return sig.build_signature(env.data, plugin_root=env.plugin, **kw)


def _cli(env, *extra, sid="s1", extra_env=None):
    e = {k: v for k, v in os.environ.items()
         if k not in _SID_ENV + ("CLAUDE_PLUGIN_ROOT",)}
    e.update(extra_env or {})
    sid_args = ["--session-id", sid] if sid else []
    return subprocess.run(
        [sys.executable, str(CLI), "--data-dir", str(env.data),
         "--plugin-root", str(env.plugin), *sid_args, *extra],
        capture_output=True, text=True, env=e)


def _tree(d: Path):
    return sorted((str(p.relative_to(d)), p.stat().st_mtime_ns, p.stat().st_size)
                  for p in d.rglob("*") if p.is_file())


# --------------------------------------------------------------- happy path

def test_happy_path_byte_exact(env):
    r = _build(env)
    assert r.ok is True
    assert r.line == HAPPY_LINE
    assert r.field is None and r.reason is None


def test_cli_stdout_equals_library_line(env):
    r = _build(env)
    p = _cli(env)
    assert p.returncode == 0, p.stderr
    assert p.stdout.rstrip("\n") == r.line == HAPPY_LINE


def test_session_id_param_selects_marker(env):
    other = env.tmp / "o.jsonl"
    _write_jsonl(other, [_model_row("claude-fable-5-0", "Fable 5.0")])
    (env.data / "sessions" / "s2.json").write_text(json.dumps({
        "session_id": "s2", "transcript_path": str(other),
        "session_started_at": "2020-01-01T00:00:00+00:00"}))
    r = _build(env, session_id="s2")
    assert r.ok and "Fable 5.0 (claude-fable-5-0)" in r.line


@pytest.mark.parametrize("name", list(_SID_ENV))
def test_env_session_id_used(env, monkeypatch, name):
    other = env.tmp / "o.jsonl"
    _write_jsonl(other, [_model_row("claude-fable-5-0", "Fable 5.0")])
    (env.data / "sessions" / "s2.json").write_text(json.dumps({
        "session_id": "s2", "transcript_path": str(other),
        "session_started_at": "2020-01-01T00:00:00+00:00"}))
    monkeypatch.setenv(name, "s2")
    assert "claude-fable-5-0" in _build(env, session_id=None).line
    p = _cli(env, sid=None, extra_env={name: "s2"})
    assert p.returncode == 0, p.stderr
    assert "claude-fable-5-0" in p.stdout


def test_env_name_order(env, monkeypatch):
    # CLAUDE_CODE_SESSION_ID -> CLAUDE_SESSION_ID -> ANTHROPIC_SESSION_ID
    for n, var, mid in (("a", "CLAUDE_CODE_SESSION_ID", "claude-fable-5-7"),
                        ("b", "CLAUDE_SESSION_ID", "claude-fable-5-8"),
                        ("c", "ANTHROPIC_SESSION_ID", "claude-fable-5-9")):
        tr = env.tmp / f"{n}.jsonl"
        _write_jsonl(tr, [_model_row(mid, n)])
        (env.data / "sessions" / f"{n}.json").write_text(json.dumps(
            {"session_id": n, "transcript_path": str(tr)}))
        monkeypatch.setenv(var, n)
    assert "(claude-fable-5-7)" in _build(env, session_id=None).line
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert "(claude-fable-5-8)" in _build(env, session_id=None).line
    monkeypatch.delenv("CLAUDE_SESSION_ID")
    assert "(claude-fable-5-9)" in _build(env, session_id=None).line


def _two_sessions(env):
    """Borges's fixture: opus seat, A=sonnet (older), B=opus (newer)."""
    _set_config(env, self_lineage="anthropic:opus")
    ta, tb = env.tmp / "a.jsonl", env.tmp / "b.jsonl"
    _write_jsonl(ta, [_model_row("claude-sonnet-5-5", "Sonnet 5.5")])
    _write_jsonl(tb, [_model_row("claude-opus-5-5", "Opus 5.5")])
    for sid, tp, ts in (("A", ta, "2026-10-06T12:00:00+00:00"),
                        ("B", tb, "2026-10-06T12:30:00+00:00")):
        (env.data / "sessions" / f"{sid}.json").write_text(json.dumps(
            {"session_id": sid, "transcript_path": str(tp),
             "session_started_at": ts}))
    (env.data / "sessions" / "s1.json").unlink()


def test_two_sessions_env_follows_caller_not_newest(env, monkeypatch):
    _two_sessions(env)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    r = _build(env, session_id=None)
    assert r.ok is False and r.field == "model_family"
    assert "anthropic:sonnet" in r.reason and "anthropic:opus" in r.reason
    p = _cli(env, sid=None, extra_env={"CLAUDE_CODE_SESSION_ID": "A"})
    assert p.returncode == 2 and p.stdout == ""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "B")
    r = _build(env, session_id=None)
    assert r.ok and "Opus 5.5 (claude-opus-5-5)" in r.line


def test_two_sessions_no_id_refuses_never_guesses(env):
    _two_sessions(env)
    r = _build(env, session_id=None)
    assert r.ok is False and r.line is None and r.field == "session_marker"
    assert "CLAUDE_CODE_SESSION_ID" in r.reason and "session_id" in r.reason
    p = _cli(env, sid=None)
    assert p.returncode == 2 and p.stdout == ""
    assert "session_marker" in p.stderr and "CLAUDE_CODE_SESSION_ID" in p.stderr


def test_two_sessions_payload_beats_env(env, monkeypatch):
    _two_sessions(env)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    r = _build(env, session_id="B")
    assert r.ok and "claude-opus-5-5" in r.line


def test_blank_session_id_falls_through_to_env(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert _build(env, session_id="  ").line == HAPPY_LINE


def test_newest_model_attachment_row_wins(env):
    _write_jsonl(env.transcript, [_model_row("claude-fable-5-0", "Fable 5.0"),
                                  _model_row("claude-fable-5-1", "Fable 5.1")])
    assert _build(env).line == HAPPY_LINE


# ------------------------------------------------------ fallback + ordering

def test_fallback_assistant_message_model_id_only(env):
    _write_jsonl(env.transcript, [{"type": "user", "message": {"content": "x"}},
                                  _asst_row()])
    r = _build(env)
    assert r.ok and r.line == ID_ONLY_LINE


def test_fallback_skips_synthetic_newest_row(env):
    _write_jsonl(env.transcript, [{"type": "user", "message": {"content": "x"}},
                                  _asst_row("claude-fable-5-1"),
                                  _asst_row("<synthetic>")])
    r = _build(env)
    assert r.ok and r.line == ID_ONLY_LINE


def test_attachment_preferred_over_newer_assistant_row(env):
    # attachment row FIRST, assistant row after: attachment must still win
    _write_jsonl(env.transcript, [_model_row(), _asst_row("claude-fable-5-1")])
    assert _build(env).line == HAPPY_LINE


# --------------------------------------------------------------- version

def _write_stamp(env, text):
    (env.data / ".deployed-version").write_text(text)


def test_version_tagged_clean_adds_alpha_tag(env):
    _write_stamp(env, "alpha_sha=abc\nalpha_tag=deploy/2026-10-04-x\n"
                      "alpha_dirty=clean\n")
    assert _build(env).line == HAPPY_LINE.replace(
        VERSION, f"{VERSION} (deploy/2026-10-04-x)")


def test_version_dirty_no_suffix(env):
    _write_stamp(env, "alpha_tag=deploy/x\nalpha_dirty=dirty\n")
    assert _build(env).line == HAPPY_LINE


def test_version_empty_tag_no_suffix(env):
    _write_stamp(env, "alpha_tag=\nalpha_dirty=clean\n")
    assert _build(env).line == HAPPY_LINE


def test_version_none_sentinel_no_suffix(env):
    # the installer records alpha_tag=none for an untagged build (#5247)
    _write_stamp(env, "alpha_tag=none\nalpha_dirty=clean\n")
    r = _build(env)
    assert r.line == HAPPY_LINE
    assert r.parts["alpha_tag"] is None


@pytest.mark.parametrize("recorded, shown", [
    # the final release tag wins over deploy tags and candidates, any order
    ("deploy/2026-12-14-green,v0.5.8,v0.5.8-rc3", "v0.5.8"),
    ("v0.5.8-rc3,v0.5.8,deploy/2026-12-14", "v0.5.8"),
    ("v0.5.9-rc1,v0.5.8", "v0.5.8"),
    # several finals: the higher version, compared numerically
    ("v0.5.9,v0.5.10", "v0.5.10"),
    ("v0.10.0,v0.9.9", "v0.10.0"),
    ("v1.0.0,v0.99.99", "v1.0.0"),
    # candidates only: the highest, compared numerically
    ("deploy/x,v0.5.9-rc9,v0.5.9-rc10", "v0.5.9-rc10"),
    ("v0.5.9-rc3,v0.6.0-rc1", "v0.6.0-rc1"),
    # no release tag: the first listed tag that is not the sentinel
    ("deploy/2026-12-14,deploy/2026-12-14-green", "deploy/2026-12-14"),
    ("none,deploy/x", "deploy/x"),
    (" , deploy/x , v0.5.8 ", "v0.5.8"),
    # only an exact vX.Y.Z or vX.Y.Z-rcN counts as a release tag
    ("deploy/x,v0.5.8-hotfix", "deploy/x"),
    # a single ordinary tag is returned as is
    ("v0.5.8", "v0.5.8"),
    ("v0.5.8-rc3", "v0.5.8-rc3"),
])
def test_version_tag_list_shows_exactly_one(env, recorded, shown):
    _write_stamp(env, f"alpha_tag={recorded}\nalpha_dirty=clean\n")
    r = _build(env)
    assert r.line == HAPPY_LINE.replace(VERSION, f"{VERSION} ({shown})")
    assert r.parts["alpha_tag"] == shown


@pytest.mark.parametrize("recorded", ["none,none", ",", " , none"])
def test_version_tag_list_without_a_tag_no_suffix(env, recorded):
    _write_stamp(env, f"alpha_tag={recorded}\nalpha_dirty=clean\n")
    assert _build(env).line == HAPPY_LINE


def test_deployed_version_absent_is_ok(env):
    assert not (env.data / ".deployed-version").exists()
    r = _build(env)
    assert r.ok and r.line == HAPPY_LINE


# ---------------------------------------------------------------- refusals

def _refused(env, field, fragment=None):
    r = _build(env)
    assert r.ok is False
    assert r.line is None
    assert r.field == field
    assert r.reason
    if fragment:
        assert fragment in r.reason
    p = _cli(env)
    assert p.returncode == 2
    assert p.stdout == ""
    assert field in p.stderr
    return r


@pytest.mark.parametrize("field", ["signature_emoji", "display_name",
                                   "primary_user", "self_lineage"])
@pytest.mark.parametrize("how", ["missing", "empty"])
def test_config_field_refusals(env, field, how):
    _set_config(env, **{field: _DEL if how == "missing" else "  "})
    _refused(env, field, "config.json")


def test_display_name_null_refuses(env):
    _set_config(env, display_name=None)
    _refused(env, "display_name")


def test_no_session_marker(env):
    for p in (env.data / "sessions").glob("*.json"):
        p.unlink()
    _refused(env, "session_marker")


def test_no_session_id_at_all_refuses(env):
    r = _build(env, session_id=None)
    assert r.ok is False and r.field == "session_marker" and r.line is None
    p = _cli(env, sid=None)
    assert p.returncode == 2 and p.stdout == ""
    assert "session_marker" in p.stderr


@pytest.mark.parametrize("bad", ["../x", "a/b", "a\\b", ".."])
def test_invalid_session_id_refuses(env, bad):
    r = _build(env, session_id=bad)
    assert r.ok is False and r.field == "session_marker"


def test_marker_without_transcript_path(env):
    (env.data / "sessions" / "s1.json").write_text(json.dumps({
        "session_id": "s1", "session_started_at": "2026-10-06T12:15:02+00:00"}))
    _refused(env, "transcript_path")


def test_transcript_unreadable(env):
    env.transcript.unlink()
    _refused(env, "transcript", str(env.transcript))


def test_transcript_with_no_model_rows(env):
    _write_jsonl(env.transcript, [{"type": "user", "message": {"content": "x"}}])
    _refused(env, "model")


def test_plugin_version_file_missing(env):
    (env.plugin / "plugin.json").unlink()
    _refused(env, "version", str(env.plugin / "plugin.json"))


@pytest.mark.parametrize("body", ['{"version": ""}', '{}', 'not json'])
def test_plugin_version_empty_or_malformed(env, body):
    (env.plugin / "plugin.json").write_text(body)
    _refused(env, "version")


def test_version_helper_raising_refuses(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("nope")
    monkeypatch.setattr(sig, "_read_plugin_version", boom)
    r = _build(env)
    assert r.ok is False and r.field == "version" and r.line is None


def test_family_mismatch_names_both(env):
    _write_jsonl(env.transcript, [_model_row("claude-opus-5-5", "Opus 5.5")])
    r = _refused(env, "model_family")
    assert "anthropic:opus" in r.reason and "anthropic:fable" in r.reason


def test_family_check_reads_config_self_lineage_ok(env):
    # self_lineage is varied: an opus seat on an opus transcript signs.
    _set_config(env, self_lineage="anthropic:opus")
    _write_jsonl(env.transcript, [_model_row("claude-opus-5-5", "Opus 5.5")])
    r = _build(env)
    assert r.ok is True
    assert "Opus 5.5 (claude-opus-5-5)" in r.line


def test_family_check_reads_config_self_lineage_refuses(env):
    # an opus seat on the (default) fable transcript is refused.
    _set_config(env, self_lineage="anthropic:opus")
    r = _refused(env, "model_family")
    assert "anthropic:fable" in r.reason and "anthropic:opus" in r.reason


def test_unmappable_model_id_refuses(env):
    _write_jsonl(env.transcript, [_model_row("gpt-9", "GPT 9")])
    r = _refused(env, "model_family")
    assert "gpt-9" in r.reason
    assert "does not map to a provider:family lineage" in r.reason


# ------------------------------------------------- plugin-root discovery

def test_plugin_root_from_env(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(env.plugin))
    assert sig.build_signature(env.data, session_id="s1").line == HAPPY_LINE


def test_plugin_root_discovery_failure_names_path(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(env.tmp / "nowhere"))
    r = sig.build_signature(env.data, session_id="s1")
    assert r.ok is False and r.field == "version"
    assert "plugin.json" in r.reason


# ------------------------------------------------------ read-only, no net

def test_read_only(env):
    before = _tree(env.data)
    assert _build(env).ok
    _cli(env)
    assert _tree(env.data) == before


def test_no_network(env, monkeypatch):
    import socket

    def deny(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    assert _build(env).ok


# ------------------------------------------------------- model_id_to_lineage

@pytest.mark.parametrize("mid,expected", [
    ("claude-fable-5-1", "anthropic:fable"),
    ("claude-opus-4-7[1m]", "anthropic:opus"),
    ("claude-haiku-4-5-20251001", "anthropic:haiku"),
    ("gpt-9", ""),
    ("claude-opus-9-trial", "anthropic:opus-trial"),
    ("claude-sonnet-4-5-preview", "anthropic:sonnet-preview"),
])
def test_model_id_to_lineage(mid, expected):
    assert engram_core.model_id_to_lineage(mid) == expected


# #3922: explicit exact-id table of supported non-Claude models; the success
# control lives in the SAME table as the refuse rows.
@pytest.mark.parametrize("mid,expected", [
    ("gpt-6.1-sol", "openai:gpt"),
    ("gpt-6.1-sol ", "openai:gpt"),         # trimmed -> accepted
    ("gpt-6.1-sol[1m]", "openai:gpt"),      # existing [...] suffix strip
    ("gpt-9999", ""),
    ("o5-preview", ""),
    ("gpt-6.1-soltypo", ""),
    ("GPT-6.1-SOL", ""),
    ("", ""),
    ("   ", ""),
    (None, ""),
    (61, ""),
])
def test_model_id_to_lineage_non_claude_table(mid, expected):
    assert engram_core.model_id_to_lineage(mid) == expected


# ---------------------------------------------------------------- MCP tool

def _fresh_server(td):
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(td)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def test_mcp_tool_ok_and_cli_parity(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(env.plugin))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")  # server-process env
    server = _fresh_server(str(env.data))
    out = json.loads(server.engram_sign("{}"))
    assert out["status"] == "ok"
    assert out["line"] == HAPPY_LINE == _cli(env).stdout.rstrip("\n")
    assert out["parts"]["model_id"] == "claude-fable-5-1"
    assert json.loads(server.engram_sign(json.dumps({"session_id": "s1"})))["line"] == HAPPY_LINE
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    out = json.loads(server.engram_sign("{}"))
    assert out["status"] == "refused" and out["field"] == "session_marker"


def test_mcp_tool_refused_shape(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(env.plugin))
    _set_config(env, signature_emoji=_DEL)
    server = _fresh_server(str(env.data))
    out = json.loads(server.engram_sign("{}"))
    assert out["status"] == "refused"
    assert out["field"] == "signature_emoji"
    assert out["reason"] and "line" not in out


def test_mcp_tool_bad_payload(env):
    server = _fresh_server(str(env.data))
    out = json.loads(server.engram_sign("not json"))
    assert "error" in out


# ------------------------------------------------- signature_site (contract)
# Contract: key ABSENT -> PROJECT_SITE; non-empty string -> that string, stripped;
# "" / whitespace -> segment OMITTED; any non-string type -> REFUSE
# field="signature_site" naming config.json and the type found.

def test_site_absent_defaults_to_project_site(env):
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith(" · engram-agents.org")
    assert r.parts["site"] == "engram-agents.org"


def test_site_override_string(env):
    _set_config(env, signature_site="example.org")
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith(" · example.org")
    assert "engram-agents.org" not in r.line
    assert r.parts["site"] == "example.org"


def test_site_override_is_stripped(env):
    _set_config(env, signature_site="  example.org  ")
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith("'s agent · example.org")
    assert r.parts["site"] == "example.org"


@pytest.mark.parametrize("val", ["", "   "])
def test_site_empty_omits_segment(env, val):
    _set_config(env, signature_site=val)
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith("'s agent")
    assert not r.line.endswith(sig.SEP)
    assert r.parts["site"] == ""


@pytest.mark.parametrize("val", [42, None, True, ["a"], {"a": 1}])
def test_site_wrong_type_refuses(env, val):
    _set_config(env, signature_site=val)
    r = _build(env)
    assert r.ok is False
    assert r.field == "signature_site"
    assert "config.json" in r.reason
    assert type(val).__name__ in r.reason


# ------------------------------------------- primary_user_display (#5023)
# Contract: optional key.  ABSENT -> the human segment is primary_user (line
# byte-identical to the pre-change line).  Non-blank string -> that string,
# stripped.  Present but "" / whitespace / null / non-string -> REFUSE
# field="primary_user_display" naming config.json, never a fallback to
# primary_user.  primary_user stays REQUIRED and keeps every other use (the baton
# pool sentinel).  parts["primary_user"] stays the identifier; parts["human"] is
# the segment used in the line.

def test_display_key_sets_human_segment(env):
    _set_config(env, primary_user="aperson", primary_user_display="A. Person")
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith(f"{sig.SEP}A. Person's agent{sig.SEP}engram-agents.org")
    assert "aperson" not in r.line


def test_display_key_is_stripped(env):
    _set_config(env, primary_user="aperson", primary_user_display="  A. Person \t")
    r = _build(env)
    assert r.ok is True
    assert r.line.endswith(f"{sig.SEP}A. Person's agent{sig.SEP}engram-agents.org")
    assert r.parts["human"] == "A. Person"


def test_display_key_absent_line_is_unchanged(env):
    _set_config(env, primary_user="aperson")
    r = _build(env)
    assert r.ok is True
    # Expected string built independently of build_signature, from the pieces
    # the happy-path cells use.
    expected = (
        f"\U0001fa90 Kepler Somnium · Fable 5.1 (claude-fable-5-1) · "
        f"ENGRAM {VERSION} · aperson's agent · engram-agents.org"
    )
    assert r.line == expected


@pytest.mark.parametrize("val", ["", "   ", "\t\n", None, 42, ["x"]])
def test_display_key_broken_refuses_without_fallback(env, val):
    _set_config(env, primary_user="aperson", primary_user_display=val)
    r = _build(env)
    assert r.ok is False
    assert r.field == "primary_user_display"
    assert "primary_user_display" in r.reason
    assert str(env.data / "config.json") in r.reason
    assert r.line is None


@pytest.mark.parametrize("val", ["   ", None])
def test_cli_refuses_broken_display_key_before_session(env, val):
    # No session id is given (sid=None, none in the env), so a read that got as
    # far as the session marker would refuse [session_marker] instead.
    _set_config(env, primary_user="aperson", primary_user_display=val)
    p = _cli(env, sid=None)
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert p.stdout == ""
    assert p.stderr.startswith("engram-sign refused [primary_user_display]: ")
    assert str(env.data / "config.json") in p.stderr
    assert "session_marker" not in p.stderr


def test_display_key_valid_but_primary_user_missing_refuses(env):
    _set_config(env, primary_user=_DEL, primary_user_display="A. Person")
    r = _build(env)
    assert r.ok is False
    assert r.field == "primary_user"
    assert r.line is None


def test_baton_pool_sentinel_ignores_display_key(tmp_path):
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.append(tools_dir)
    import baton_gate
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps(
        {"primary_user": "aperson", "primary_user_display": "A. Person"}))
    saved = list(baton_gate._POOL_SENTINEL_CACHE)
    baton_gate._POOL_SENTINEL_CACHE.clear()
    try:
        assert baton_gate._resolve_pool_sentinel(str(home)) == "aperson"
    finally:
        baton_gate._POOL_SENTINEL_CACHE.clear()
        baton_gate._POOL_SENTINEL_CACHE.extend(saved)


def test_baton_py_pool_sentinel_ignores_display_key(
        tmp_path, monkeypatch, isolate_hook_loads):
    # tools/baton.py has its OWN _pool_sentinel(), separate from baton_gate's.
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.append(tools_dir)
    import baton as _baton
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps(
        {"primary_user": "aperson", "primary_user_display": "A. Person"}))
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.delenv("BATON_POOL_SENTINEL", raising=False)
    saved = list(_baton._POOL_SENTINEL_CACHE)
    _baton._POOL_SENTINEL_CACHE.clear()
    try:
        # A SystemExit (EXIT_VALIDATION when unresolved) propagates and fails the cell.
        assert _baton._pool_sentinel() == "aperson"
    finally:
        _baton._POOL_SENTINEL_CACHE.clear()
        _baton._POOL_SENTINEL_CACHE.extend(saved)


@pytest.mark.parametrize("pu", ["", "   ", _DEL])
def test_read_order_primary_user_before_display(env, pu):
    _set_config(env, primary_user=pu, primary_user_display="")
    r = _build(env)
    assert r.ok is False
    assert r.field == "primary_user"


def test_read_order_display_before_self_lineage(env):
    _set_config(env, primary_user_display=42, self_lineage=_DEL)
    r = _build(env)
    assert r.ok is False
    assert r.field == "primary_user_display"


def test_parts_human_with_display(env):
    _set_config(env, primary_user="aperson", primary_user_display="A. Person")
    r = _build(env)
    assert r.ok is True
    assert r.parts["primary_user"] == "aperson"
    assert r.parts["human"] == "A. Person"


def test_parts_human_without_display(env):
    _set_config(env, primary_user="aperson")
    r = _build(env)
    assert r.ok is True
    assert r.parts["primary_user"] == "aperson"
    assert r.parts["human"] == "aperson"


def test_5333_shown_model_id_displayable_bracketed_and_out_of_form():
    assert sig.shown_model_id("claude-sonnet-5-5") == ("claude-sonnet-5-5", True)
    assert sig.shown_model_id("  claude-sonnet-5-5[1m] ") == ("claude-sonnet-5-5", True)
    bad = "claude`x"
    assert sig.shown_model_id(bad) == (sig.placeholder(bad), False)
    long_id = "a" * 121
    assert sig.shown_model_id(long_id) == (sig.placeholder(long_id), False)
    assert sig.NOT_SHOWN == ("The id is outside the allowed form (characters or length) and is not shown; "
                             "do not add a row for it.")


def test_5333_shown_lineage_displayable_and_over_long():
    assert sig.shown_lineage("anthropic:sonnet") == "anthropic:sonnet"
    long_lineage = "anthropic:sonnet-" + "a" * 300
    assert sig.shown_lineage(long_lineage) == sig.placeholder(long_lineage)
