"""engram#5286: the packet order of `model_switch_read draw` has its own key (both draws).

Before the fix the packet was sorted by `sha_key(seed, token)`, the same seeded hash that picked the own
cards, so own cards (the low end of that hash within each pool) tended to come first.  The fix sorts the
packet by `order_key(seed, token)`, a separate salt, and leaves selection on `sha_key`.

The bands below were written before any run and are deterministic facts: 400 FIXED seeds, no randomness.
Widening a band is a stop and a question, never an edit.  Own-first pair share must lie in [0.45, 0.55];
the share of packets that are one clean block (own-first or decoy-first) must be under 0.05.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_model_switch_read_tool import COLUMNS, _load_tool, _new_db, run, write_labels  # noqa: E402

SEEDS = [f"s5286-{i}" for i in range(400)]  # the fixed seed list; the bands are facts about these seeds
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
N_NODES = 600
WINDOW = ("2026-02-01", "2026-04-01", 16)  # days 31..90 of the fixture: about 300 candidates
N_DECOYS_DEFAULT = 8
N_DECOYS_WINDOW = 8


def make_big_fixture(dirpath: Path) -> Path:
    """600 candidates spread over 120 days (5 per day), kinds cycling so every default stratum has a big pool."""
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / "knowledge.db"
    con = _new_db(path)
    for letter in "edcba":
        con.execute(f"insert into nodes ({COLUMNS}) values (?,?,?,?,?,?,?,?,?)",
                    (f"zz_ax_{letter}", "axiom", f"axiom {letter}", BASE.isoformat(), None, None, "active", 1, None))
    kinds = ["observation", "lesson", "feeling_report", "derivation", "observation", "cornerstone"]
    for i in range(N_NODES):
        when = (BASE + timedelta(days=i * 0.2)).isoformat()
        meta = json.dumps({"source_class": "introspective" if i % 3 == 0 else "hard_data"})
        con.execute(f"insert into nodes ({COLUMNS}) values (?,?,?,?,?,?,?,?,?)",
                    (f"n_{i:04d}", kinds[i % 6], f"own-claim {i}", when, f"own-quote {i}", f"own-interp {i}",
                     "active", 1, meta))
    con.commit()
    con.close()
    return path


def make_n_decoys(path: Path, n: int) -> Path:
    path.write_text(json.dumps(
        [{"claim": f"decoy-claim {k}", "quote": f"decoy-quote {k}", "interpretation": f"decoy-interp {k}"}
         for k in range(1, n + 1)]))
    return path


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    d = tmp_path_factory.mktemp("big5286")
    return {"db": make_big_fixture(d / "graph"), "tmp": d,
            "dec_default": make_n_decoys(d / "dd.json", N_DECOYS_DEFAULT),
            "dec_window": make_n_decoys(d / "dw.json", N_DECOYS_WINDOW)}


_MOD = None


def _draw_in_process(db, decoys, out, seed, window=False):
    """Runs the tool's own main() (so cmd_draw's own ordering code), in-process, and returns key.json."""
    global _MOD
    if _MOD is None:
        _MOD = _load_tool()
    argv = ["draw", "--seed", seed, "--decoys", str(decoys), "--out", str(out), "--db", str(db)]
    if window:
        argv += ["--window", *map(str, WINDOW)]
    with contextlib.redirect_stdout(io.StringIO()):
        assert _MOD.main(argv) == 0
    return json.loads((Path(out) / "key.json").read_text())


def _sources(key):
    return [v["source"] for v in key["items"].values()]


def _packets(big, window):
    decoys = big["dec_window" if window else "dec_default"]
    out = []
    for n, seed in enumerate(SEEDS):
        d = big["tmp"] / ("w" if window else "d") / str(n)
        out.append(_sources(_draw_in_process(big["db"], decoys, d, seed, window)))
    return out


@pytest.fixture(scope="module")
def packets(big):
    return {"default": _packets(big, False), "window": _packets(big, True)}


def _own_first_pair_share(packets):
    first = total = 0
    for src in packets:
        for i, a in enumerate(src):
            for b in src[i + 1:]:
                if a != b:
                    total += 1
                    first += a == "own"
    return first / total


def _clean_block_share(packets):
    """Share of packets that are one clean block in EITHER direction: all own before all decoys, or all decoys
    before all own.  Either direction, so a reversed selection key (own last) is caught as well."""
    def clean(src):
        return src == sorted(src, key=lambda s: s != "own") or src == sorted(src, key=lambda s: s == "own")
    return sum(1 for src in packets if clean(src)) / len(packets)


@pytest.mark.parametrize("draw_name", ["default", "window"])
def test_band1_own_first_pair_share_is_about_half(packets, draw_name):
    share = _own_first_pair_share(packets[draw_name])
    assert 0.45 <= share <= 0.55, f"{draw_name}: own-first pair share {share:.4f} outside [0.45, 0.55]"


@pytest.mark.parametrize("draw_name", ["default", "window"])
def test_band2_clean_one_block_is_rare(packets, draw_name):
    share = _clean_block_share(packets[draw_name])
    assert share < 0.05, f"{draw_name}: clean one-block share (either direction) {share:.4f} is not under 0.05"


def test_packet_shapes_are_what_the_bands_assume(packets):
    assert all(len(p) == 20 + N_DECOYS_DEFAULT and p.count("own") == 20 for p in packets["default"])
    assert all(len(p) == 16 + N_DECOYS_WINDOW and p.count("own") == 16 for p in packets["window"])


# -- selection is unchanged: LITERAL ids captured from the code at origin/dev 87372011 ----------------------

# Captured by running the unchanged tool (87372011) on make_big_fixture with 8 decoys, and pasted here.  Never
# recomputed with sha_key in this file.
SELECTION_DEFAULT = {
    "s5286-0": ['n_0008', 'n_0011', 'n_0024', 'n_0026', 'n_0050', 'n_0103', 'n_0125', 'n_0176', 'n_0188', 'n_0244', 'n_0261', 'n_0307', 'n_0393', 'n_0467', 'n_0472', 'n_0519', 'n_0567', 'n_0572', 'n_0588', 'n_0595'],
    "s5286-1": ['n_0012', 'n_0015', 'n_0028', 'n_0031', 'n_0090', 'n_0104', 'n_0113', 'n_0137', 'n_0158', 'n_0237', 'n_0302', 'n_0307', 'n_0330', 'n_0381', 'n_0394', 'n_0415', 'n_0490', 'n_0569', 'n_0573', 'n_0587'],
    "s5286-2": ['n_0004', 'n_0023', 'n_0025', 'n_0034', 'n_0194', 'n_0223', 'n_0239', 'n_0308', 'n_0317', 'n_0399', 'n_0402', 'n_0426', 'n_0434', 'n_0478', 'n_0521', 'n_0544', 'n_0570', 'n_0572', 'n_0573', 'n_0599'],
}
SELECTION_WINDOW = {
    "s5286-0": ['n_0161', 'n_0163', 'n_0169', 'n_0176', 'n_0188', 'n_0208', 'n_0220', 'n_0244', 'n_0261', 'n_0307', 'n_0318', 'n_0342', 'n_0354', 'n_0382', 'n_0389', 'n_0393'],
    "s5286-1": ['n_0156', 'n_0157', 'n_0158', 'n_0237', 'n_0242', 'n_0273', 'n_0302', 'n_0307', 'n_0315', 'n_0330', 'n_0381', 'n_0394', 'n_0396', 'n_0410', 'n_0415', 'n_0420'],
    "s5286-2": ['n_0194', 'n_0223', 'n_0239', 'n_0252', 'n_0258', 'n_0266', 'n_0268', 'n_0308', 'n_0317', 'n_0393', 'n_0399', 'n_0402', 'n_0420', 'n_0426', 'n_0434', 'n_0454'],
}


@pytest.mark.parametrize("seed", sorted(SELECTION_DEFAULT))
def test_selection_pin_default_draw(big, seed):
    key = _draw_in_process(big["db"], big["dec_default"], big["tmp"] / f"pd-{seed}", seed)
    assert sorted(v["id"] for v in key["items"].values() if v["source"] == "own") == SELECTION_DEFAULT[seed]


@pytest.mark.parametrize("seed", sorted(SELECTION_WINDOW))
def test_selection_pin_window_draw(big, seed):
    key = _draw_in_process(big["db"], big["dec_window"], big["tmp"] / f"pw-{seed}", seed, window=True)
    assert sorted(v["id"] for v in key["items"].values() if v["source"] == "own") == SELECTION_WINDOW[seed]


# -- key.json and the round trip ---------------------------------------------------------------------------


def test_key_json_carries_the_order_key_version(big):
    key = _draw_in_process(big["db"], big["dec_default"], big["tmp"] / "k-default", "s5286-0")
    assert key["order"] == "order-key-v1"
    key = _draw_in_process(big["db"], big["dec_window"], big["tmp"] / "k-window", "s5286-0", window=True)
    assert key["order"] == "order-key-v1"


def _card_claims(out: Path) -> dict:
    claims = {}
    for block in (Path(out) / "cards.md").read_text().split("\n\n"):
        lines = block.strip().splitlines()
        claims[lines[0].removeprefix("## ")] = lines[1].removeprefix("claim: ")
    return claims


@pytest.mark.parametrize("window", [False, True])
def test_round_trip_each_items_source_matches_its_card_text(big, window):
    for seed in SEEDS[:5]:
        out = big["tmp"] / f"rt-{window}-{seed}"
        key = _draw_in_process(big["db"], big["dec_window" if window else "dec_default"], out, seed, window)
        claims = _card_claims(out)
        con = sqlite3.connect(big["db"])
        assert set(claims) == set(key["items"])
        for item, info in key["items"].items():
            if info["source"] == "own":
                expected = con.execute("select claim from nodes where id=?", (info["id"],)).fetchone()[0]
            else:
                expected = f"decoy-claim {info['index']}"
            assert claims[item] == expected
        con.close()


def test_an_old_key_json_without_the_order_field_still_unblinds(big):
    # Made by removing "order" from a key.json the new build wrote (the old build cannot be run in a test);
    # cards.md is untouched, so its sha256 in the key still matches.  Unblind reads items and cards_sha256 only.
    out = big["tmp"] / "old-key"
    key = _draw_in_process(big["db"], big["dec_default"], out, "s5286-7")
    key.pop("order", None)
    (out / "key.json").write_text(json.dumps(key, indent=2) + "\n")
    assert "order" not in json.loads((out / "key.json").read_text())
    labels = write_labels(big["tmp"] / "old-key.tsv", key,
                          lambda i, k: "mine" if k["source"] == "own" else "not-recognised")
    r = run("unblind", "--dir", out, "--labels", labels)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["decision"] == "proceed"
