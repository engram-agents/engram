"""Memory tier 1 is retired (#1220); the viz and the handbook must not show it (#1636).

Contract:
C1. graph.js has no "Tier 1 (working" text.  The viewer's tier labels and
    computeTiers are gone altogether (#5501); test_limit_anchor_only_5501.py
    pins that.
C2. Handbook section 5 (docs/handbook/01-substrate.md) has no ``tier1_max_nodes``
    and no "Tier 1 (working memory" text, says tier 1 is retired (#1220), that
    tier2_max_nodes only sets the ranking's importance anchor and that every
    current note is searched (#5501); the ``_importance_anchor()`` bullet names
    tier2_max_nodes only; the config-keys line and key-constants line no longer
    list tier 1.

Not touched (same word, other concepts): the retrieval-pipeline Tier 1, the
recall-summary Tier 1, trust tiers, edge tiers.  These are source-text cells.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GRAPH_JS = (ROOT / "src/engram/viz/static/graph.js").read_text(encoding="utf-8")
HANDBOOK = (ROOT / "docs/handbook/01-substrate.md").read_text(encoding="utf-8")


def _section5():
    m = re.search(r"## \*\*5\. Importance Decay.*?(?=\n---\n)", HANDBOOK, re.S)
    assert m, "section 5 not found"
    return m.group(0)


# ---- C1 ----
def test_c1_no_tier1_working_text():
    assert "Tier 1 (working" not in GRAPH_JS


# ---- C2 ----
def test_c2_no_tier1_max_nodes_in_section5():
    assert "tier1_max_nodes" not in _section5()


def test_c2_no_tier1_working_memory_text():
    assert "Tier 1 (working memory" not in _section5()


def test_c2_says_retired_and_only_an_anchor():
    s = _section5()
    assert "#1220" in s and "retired" in s
    assert "sets the anchor that normalises importance in the ranking; it limits nothing" in s
    assert "search every current node" in s
    assert "Two-tier" not in s and "queryable" not in s


def test_c2_anchor_bullet_names_the_key():
    bullet = next(l for l in _section5().splitlines() if l.startswith("- `_importance_anchor()`"))
    assert "tier2_max_nodes" in bullet
    assert "tier1" not in bullet.lower()


def test_c2_config_keys_line_has_no_tier1():
    line = next(l for l in _section5().splitlines() if l.startswith("Columns:"))
    assert "tier2_max_nodes" in line and "tier1" not in line.lower()


def test_c2_key_constants_line_has_no_tier1_max():
    line = next(l for l in _section5().splitlines() if l.startswith("**key constants**"))
    assert "`tier2_max_nodes` default 10000 " in line
    assert "Tier 1 max" not in line
