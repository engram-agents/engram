"""Contract tests for #3058 round 2: ONE source for the tier2_max_nodes default.

Contract (stated by the spec, written before the implementation):

  T1  with a config whose ``memory`` block lacks ``tier2_max_nodes``, on a graph
      of 1,500 searchable nodes with distinct importance scores,
      ``core._get_tier_threshold(conn, 2)`` is 0.0 (1,500 is above the old
      default 1000 and below the new 10000).
  T2  no ``.py`` under src/engram carries a numeric default of the key, in the
      shapes ``.get("tier2_max_nodes", <digits>)`` or ``"tier2_max_nodes": <digits>``,
      except the sandbox literal (allowlisted by file AND enclosing function)
      and the viz literal (covered by T4).
  T3  with the tier A/B test enabled and no base ``tier2_max_nodes`` in config,
      the A/B summary's ``base.tier2_max_nodes`` is DEFAULT_TIER2_MAX_NODES and
      ``base.threshold`` equals ``_get_tier_threshold(conn, 2)``.
  T4  the viz literal equals ``engram_core.DEFAULT_TIER2_MAX_NODES``.
"""

from __future__ import annotations

import ast
import atexit
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402,F401
import engram_query  # noqa: E402

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_tier2_default_3058_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

_NOW = "2026-01-01T00:00:00"
SRC = Path(__file__).resolve().parent.parent / "src" / "engram"


def _fresh():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    fresh_module(engram_query)
    core = sys.modules["engram_core"]
    qry = importlib.import_module("engram_query")
    core._configure_paths(TEST_DIR)
    core._ensure_data_dir()
    return core, qry


def _insert_many(core, n, claim_prefix="tierdefault"):
    conn = core._get_db()
    try:
        for i in range(n):
            conn.execute(
                "INSERT INTO nodes (id, type, claim, created_at, is_current, "
                "status, confidence, importance_score, quote_type, metadata) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"ob_{i:05d}", "observation_factual", f"{claim_prefix} node {i}",
                 _NOW, 1, None, 0.85, 0.1 + i / 10000.0, "hard_data", "{}"),
            )
        conn.commit()
    finally:
        conn.close()


def _no_key_memory(core, **extra):
    """A memory block that lacks tier2_max_nodes entirely."""
    mem = {"decay_base": 1.014, "current_turn": 0}
    mem.update(extra)
    core._get_memory_config = lambda: dict(mem)


# ---------------------------------------------------------------------------
# T1
# ---------------------------------------------------------------------------

def test_t1_threshold_default_is_above_old_1000():
    core, _ = _fresh()
    _no_key_memory(core)
    _insert_many(core, 1500)
    conn = core._get_db()
    try:
        assert core._get_tier_threshold(conn, 2) == 0.0
    finally:
        conn.close()


def test_t1_constant_value():
    core, _ = _fresh()
    assert core.DEFAULT_TIER2_MAX_NODES == 10000


# ---------------------------------------------------------------------------
# T2
# ---------------------------------------------------------------------------

_SHAPES = (
    re.compile(r"""\.get\(\s*["']tier2_max_nodes["']\s*,\s*\d+"""),
    re.compile(r"""["']tier2_max_nodes["']\s*:\s*\d+"""),
)
# (relative path, enclosing function name) -- by function name, never by line.
_ALLOWED = {
    ("engram_core.py", "_sandbox"),   # the sandbox keeps its own literal (see its comment)
    ("viz/data/config.py", "_resolve_agent_config"),  # parity-tested by T4
}


def _enclosing_function(tree, lineno):
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            if node.lineno <= lineno <= end:
                if best is None or node.lineno > best.lineno:
                    best = node
    return best.name if best else None


def _numeric_default_hits():
    hits = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "tier2_max_nodes" not in text:
            continue
        tree = ast.parse(text)
        rel = path.relative_to(SRC).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(s.search(line) for s in _SHAPES):
                hits.append((rel, lineno, _enclosing_function(tree, lineno)))
    return hits


def test_t2_no_stray_numeric_default_literals():
    bad = [(f, l, fn) for f, l, fn in _numeric_default_hits()
           if (f, fn) not in _ALLOWED and not (f, fn) == ("engram_core.py", None)]
    # engram_core.py literal outside a function would be a stray too:
    bad += [(f, l, fn) for f, l, fn in _numeric_default_hits()
            if (f, fn) == ("engram_core.py", None)]
    assert not bad, "numeric tier2_max_nodes default(s) outside the constant:\n" + \
        "\n".join(f"  {f}:{l} (in {fn})" for f, l, fn in bad)


def test_t2_scan_discriminates():
    """The scanner does see a planted literal and the allowlisted sandbox one."""
    seen = {(f, fn) for f, _, fn in _numeric_default_hits()}
    assert ("engram_core.py", "_sandbox") in seen, seen
    assert _SHAPES[0].search('x = mem.get("tier2_max_nodes", 1000)')
    assert _SHAPES[1].search('{"tier2_max_nodes": 2000}')
    assert not _SHAPES[0].search('mem.get("tier2_max_nodes", DEFAULT_TIER2_MAX_NODES)')


# ---------------------------------------------------------------------------
# T3
# ---------------------------------------------------------------------------

def test_t3_ab_base_cap_is_the_default_and_threshold_matches():
    core, qry = _fresh()
    _no_key_memory(core, test={"enabled": True, "tier2_max_nodes": 2})
    _insert_many(core, 1500, claim_prefix="ababmarker")
    out = json.loads(qry._surface_impl(query="ababmarker", top_k=10, semantic=False))
    ab = out["tier_ab"]
    conn = core._get_db()
    try:
        expected = core._get_tier_threshold(conn, 2)
    finally:
        conn.close()
    assert ab["base"]["tier2_max_nodes"] == core.DEFAULT_TIER2_MAX_NODES
    assert ab["base"]["threshold"] == round(expected, 4)


# ---------------------------------------------------------------------------
# T4
# ---------------------------------------------------------------------------

def test_t4_viz_default_matches_core_constant(tmp_path):
    core, _ = _fresh()
    from viz import agents as viz_agents
    from viz.data import config as viz_config_data
    saved = viz_agents.AGENTS
    try:
        viz_agents.AGENTS = {}
        cfg = viz_config_data._resolve_agent_config("nonexistent")
    finally:
        viz_agents.AGENTS = saved
    assert cfg["tier2_max_nodes"] == core.DEFAULT_TIER2_MAX_NODES
