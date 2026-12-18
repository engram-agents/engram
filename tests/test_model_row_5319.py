"""Cells for engram#5319 (ask 1): the measured ``gpt-6.3-astra`` row in the exact table.

Cell 1: parser + lineage mapping.  Cell 2: build_signature ok with the id in
the line.  Cell 3: unlisted neighbours still refuse, including the catalog-only
sibling ``gpt-6.2-astra`` (a ``startswith("gpt-6.")`` rule must redden THIS
cell).  Cell 4: a foreign self_lineage seat reporting the id refuses with the
model-identity message.  Cell 5: the PreToolUse gate lets a matching seat
through silently (no ``unmapped_model`` notice).  Fixture cell: the measured-ids
file and the table hold the same set of ids.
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
from test_model_gate_4596 import (  # noqa: E402,F401
    asst, call_row, fast, hook, home, out, pay, set_lineage, write_jsonl)

NEW = "gpt-6.3-astra"
NEIGHBOURS = ["gpt-6.3", "gpt-6.3-astra-preview", "gpt-6.4-astra", "gpt-6.2-astra"]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "model_ids_measured.tsv"


# ---------------------------------------------------------------- cell 1

def test_cell1_parse_model_id():
    assert engram_trust._parse_model_id(NEW) == {
        "provider": "openai", "family": "gpt", "version": "6.3"}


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


# ---------------------------------------------------------------- cell 5

def test_cell5_gate_allows_the_measured_id_silently(hook, home, tmp_path):
    set_lineage(home, "openai:gpt")
    t = write_jsonl(tmp_path / "t.jsonl", [asst("gpt-6.2-sol"), call_row(NEW, "toolu_01")])
    assert hook.decide(pay(tpath=t), home) is None


# ---------------------------------------------------------------- fixture cell

def _fixture_ids():
    ids = []
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        mid, source = line.split("\t", 1)
        assert source.strip(), f"{mid}: no source"
        ids.append(mid)
    return ids


def test_fixture_ids_all_map_and_equal_the_table_keys():
    ids = _fixture_ids()
    assert len(ids) == len(set(ids))
    for mid in ids:
        assert engram_core.model_id_to_lineage(mid) != "", mid
    assert set(ids) == set(engram_trust._NON_CLAUDE_MODEL_TABLE)
