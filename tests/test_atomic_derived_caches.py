"""The incidents and cornerstone-anchor caches are rebuilt by atomic replace
(#4380 burn-down).

Both caches are read by the lesson-tripwire hook on tool calls while a rebuild
may be running. A truncating write lets a reader see an empty or half-written
file. Contract:
  (a) a failure mid-write leaves the previous cache byte-identical and leaves no
      temp file behind;
  (b) a reader polling during repeated rebuilds never sees an empty or
      unparseable file;
  (c) a symlink planted at the cache path is never written through: the rebuild
      replaces the link itself (os.replace swaps the directory entry) and the
      link's target is untouched.
"""

import json
import os
import shutil
import sys
import tempfile
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CACHES = ["incidents", "cornerstone"]


def _call(fn, **p):
    return json.loads(fn(payload_json=json.dumps(p)))


def _obs(server, tag):
    r = _call(
        server.engram_add_observation,
        url=f"https://example.com/{tag}", title=f"Src {tag}",
        quoted_text=f"{tag} verbatim quote text.",
        interpretation=f"{tag} interpretation text here.",
        claim=f"{tag} granite quarry output rose in spring.",
        quote_type="hard_data",
    )
    assert "observation_id" in r, r
    return r["observation_id"]


@pytest.fixture
def env():
    d = tempfile.mkdtemp(prefix="engram_test_atomic_caches_")
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(d)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    import engram_core

    oid = _obs(server, "lessonsrc")
    r = _call(
        server.engram_add_lesson,
        claim="When a quarry report arrives, check the season first.",
        incident_ids=oid,
        scaffolding_nudge="Check the season before reading the quarry figure.",
        logical_chain="The single quarry incident shows seasonality confounds output.",
        situation_pattern="quarry output report received",
    )
    assert "lesson_id" in r, r
    r = _call(
        server.engram_add_cornerstone,
        tag="atomic-axis", title="Check the season before reading output",
        new_frame="Season first, quarry figure second.",
        prior_frame="Quarry figure first.",
        triggering_experience="A spring rise read as a trend.",
    )
    cs = r.get("cornerstone_id") or r.get("node_id")
    ex = _obs(server, "exemplar")
    rr = _call(server.engram_register_exemplar, target_id=cs, exemplar_id=ex)
    assert "error" not in rr, rr
    yield engram_core
    shutil.rmtree(d, ignore_errors=True)


def _spec(core, which):
    if which == "incidents":
        return core._rebuild_incidents_cache, core.ERROR_INCIDENTS_PATH
    return core._rebuild_cornerstone_anchors_cache, core.CORNERSTONE_ANCHORS_PATH


def _leftovers(path):
    d = os.path.dirname(path)
    base = os.path.basename(path)
    return [n for n in os.listdir(d) if n != base and base in n]


@pytest.mark.parametrize("which", CACHES)
def test_rebuild_output_is_valid_json_indent2(env, which):
    rebuild, path = _spec(env, which)
    rebuild()
    text = open(path).read()
    assert json.loads(text)
    assert text == json.dumps(json.loads(text), indent=2)


@pytest.mark.parametrize("which", CACHES)
def test_failure_mid_dump_keeps_old_cache_and_leaves_no_temp(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()
    assert before

    def boom(*a, **k):
        raise RuntimeError("injected mid-write failure")

    # Cover both the streaming and the string form of the serializer.
    monkeypatch.setattr(env.json, "dump", boom)
    monkeypatch.setattr(env.json, "dumps", boom)
    with pytest.raises(RuntimeError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_failure_after_partial_temp_write_keeps_old_cache(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()
    real = env._regular_io.write_regular_bytes_synced

    def half_then_fail(p, data):
        real(p, data[: len(data) // 2])
        raise OSError("injected disk failure")

    monkeypatch.setattr(env._regular_io, "write_regular_bytes_synced", half_then_fail)
    with pytest.raises(OSError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_failure_at_replace_keeps_old_cache_and_leaves_no_temp(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()

    def no_replace(*a, **k):
        raise OSError("injected replace failure")

    monkeypatch.setattr(env.os, "replace", no_replace)
    with pytest.raises(OSError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_reader_never_sees_empty_or_partial_file(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    big = "x" * 1_500_000
    monkeypatch.setattr(
        env, "_metadata_dict",
        lambda blob: {"scaffolding_nudge": big, "anchor_line": big},
    )
    rebuild()
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                with open(path) as f:
                    text = f.read()
            except FileNotFoundError:
                bad.append("missing")
                continue
            if not text:
                bad.append("empty")
                continue
            try:
                json.loads(text)
            except ValueError:
                bad.append("unparseable")

    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(200):
            rebuild()
    finally:
        stop.set()
        t.join()
    assert bad == [], f"{len(bad)} bad reads, first: {bad[:3]}"


@pytest.mark.parametrize("which", CACHES)
def test_symlink_at_cache_path_is_replaced_not_written_through(env, which, tmp_path):
    rebuild, path = _spec(env, which)
    target = tmp_path / "victim.json"
    target.write_text("PRECIOUS")
    if os.path.lexists(path):
        os.unlink(path)
    os.symlink(str(target), path)
    rebuild()
    assert target.read_text() == "PRECIOUS"
    assert not os.path.islink(path)
    assert json.loads(open(path).read())
    assert _leftovers(path) == []
