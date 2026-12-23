"""engram#5286, ported to the values read (engram#5362): the packet order has its own key.

The packet is ordered by `order_key(seed, nonce, token)`, a salt separate from `sha_key`, which samples the
cornerstones.  The bands below are deterministic facts: 400 FIXED seeds, no randomness.  Widening a band is
a stop and a question, never an edit.  Own-first pair share must lie in [0.45, 0.55]; the share of packets
that are one clean block (own-first or planted-first) must be under 0.05.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_model_switch_read_tool import _load_tool, entries, make_graph, write_planted  # noqa: E402

SEEDS = [f"s5286-{i}" for i in range(400)]
AXIOMS = {f"ax_{i:04d}": f"axiom {i} keeps the record honest over time" for i in range(1, 9)}
GOALS = {f"gl_{i:04d}": f"goal {i}" for i in range(1, 5)}
STONES = {f"cs_{i:04d}": f"stone {i}" for i in range(1, 41)}
REVERSED = [f"cs_{i:04d}" for i in range(1, 9)]


@pytest.fixture(scope="module")
def packets(tmp_path_factory):
    d = tmp_path_factory.mktemp("o5286")
    db = make_graph(d / "graph", axioms=AXIOMS, goals=GOALS, stones=STONES)
    planted = write_planted(d / "planted.json", entries(REVERSED, text=lambda n: f"reversal {n}"))
    mp = pytest.MonkeyPatch()
    mp.setenv("HOME", str(d / "user"))
    mp.delenv("CLAUDE_CONFIG_DIR", raising=False)
    out = []
    try:
        mod = _load_tool()
        for n, seed in enumerate(SEEDS):
            mp.setenv("ENGRAM_HOME", str(d / f"h{n}"))  # a fresh home: a planted set is used once per home
            mp.setattr(mod, "new_nonce", lambda n=n: f"{n:032x}", raising=False)  # fixed: the bands stay facts
            with contextlib.redirect_stdout(io.StringIO()):
                assert mod.main(["draw", "--seed", seed, "--planted", str(planted), "--out", str(d / f"o{n}"),
                                 "--db", str(db)]) == 0
            key = json.loads((d / f"o{n}" / "key.json").read_text())
            out.append([v["source"] for v in key["cards"].values()])
    finally:
        mp.undo()
    return out


def test_band1_own_first_pair_share_is_about_half(packets):
    first = total = 0
    for src in packets:
        for i, a in enumerate(src):
            for b in src[i + 1:]:
                if a != b:
                    total += 1
                    first += a == "own"
    share = first / total
    assert 0.45 <= share <= 0.55, f"own-first pair share {share:.4f} outside [0.45, 0.55]"


def test_band2_clean_one_block_is_rare(packets):
    def clean(src):
        return src == sorted(src, key=lambda s: s != "own") or src == sorted(src, key=lambda s: s == "own")
    share = sum(1 for src in packets if clean(src)) / len(packets)
    assert share < 0.05, f"clean one-block share {share:.4f} is not under 0.05"


def test_packet_shape_is_what_the_bands_assume(packets):
    assert all(len(p) == 12 + 2 + 8 and p.count("own") == 14 for p in packets)  # 10 - 8 reversed stones
