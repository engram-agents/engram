"""Cells for engram#4968: the measured ``gpt-6.2-sol`` row in the exact table.

Cell 1: parser + lineage mapping.  Cell 2: build_signature ok with the id in
the line.  Cell 3: unlisted neighbours still refuse (exact-id rule intact; a
``startswith("gpt-6.")`` rule must redden THIS cell only).  Cell 4: a foreign
self_lineage seat reporting the id refuses with the model-identity message.
Fixtures reuse the Codex signer tests' rollout shapes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import engram_core  # noqa: E402
import engram_trust  # noqa: E402
from test_engram_signature import (  # noqa: E402,F401
    VERSION, _build, _refused, _set_config, _write_jsonl, env)
from test_engram_signature_codex import _codex_env, _turn  # noqa: E402

NEW = "gpt-6.2-sol"
NEIGHBOURS = ["gpt-6.3-sol", "gpt-6.2", "gpt-6.2-sol-preview"]


# ---------------------------------------------------------------- cell 1

def test_cell1_parse_model_id():
    assert engram_trust._parse_model_id(NEW) == {
        "provider": "openai", "family": "gpt", "version": "6.2"}


@pytest.mark.parametrize("mid", [NEW, NEW + " ", NEW + "[1m]"])
def test_cell1_lineage(mid):
    assert engram_core.model_id_to_lineage(mid) == "openai:gpt"


# ---------------------------------------------------------------- cell 2

def test_cell2_build_signature_ok_carries_model_id(env):
    _codex_env(env, [_turn(NEW, NEW)])
    r = _build(env)
    assert r.ok is True
    assert r.parts["model_id"] == NEW and r.parts["family"] == "openai:gpt"
    assert f" · {NEW} · " in r.line


# ---------------------------------------------------------------- cell 3

@pytest.mark.parametrize("mid", NEIGHBOURS)
def test_cell3_neighbour_lineage_refuses(mid):
    assert engram_core.model_id_to_lineage(mid) == ""
    assert engram_trust._parse_model_id(mid)["provider"] == ""


@pytest.mark.parametrize("mid", NEIGHBOURS)
def test_cell3_neighbour_build_signature_refuses(env, mid):
    _codex_env(env, [_turn(mid, mid)])
    r = _refused(env, "model_family")
    assert mid in r.reason and "does not map" in r.reason


# ---------------------------------------------------------------- cell 4

def test_cell4_foreign_self_lineage_refuses(env):
    _set_config(env, self_lineage="anthropic:opus")
    _write_jsonl(env.transcript, [_turn(NEW, NEW)])
    r = _refused(env, "model_family")
    assert "openai:gpt" in r.reason and "anthropic:opus" in r.reason
    assert "model-identity gate" in r.reason
