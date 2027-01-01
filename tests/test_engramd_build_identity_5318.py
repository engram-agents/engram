"""Contract tests: the owner says which build it was started from, and a pure function compares that
with the installed tree (engram#5318, slice 1, part of #2652). Written before the implementation.

  1. The build writes `build_commit` (the sha segment of the one build_version) into
     `.engram-build-manifest.json`; the key is omitted when it is `unknown`.
  2. `ping` may carry `build_stamp` and `build_commit` and nothing else new, read ONCE at owner start
     from the manifest beside engramd_owner.py.
  3. build_stamp = exactly 14 ASCII digits; build_commit = g?[0-9a-f]{7,40} (full match). Anything else,
     or an unusable manifest, is OMITTED, and the owner still starts.
  4. compare_build_identity: equal (no line) / stale / unknown; lines carry no raw value.

Wiring into SessionStart is slice 3 and is not tested here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from _owner_platform import requires_supported_owner
from _owner_store import seed_current_store

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import engramd_client as ec  # noqa: E402

MANIFEST = ".engram-build-manifest.json"
STAMP = "20261218143804"
STAMP2 = "20261219000000"
COMMIT = "1a2b3c4d"
COMMIT2 = "9f8e7d6c"
BOTH = {"build_stamp": STAMP, "build_commit": COMMIT}
OLD_REPLY = {"contract_version": "1.5", "store_path": "/somewhere/knowledge.db"}


def bi():
    import engram_build_identity

    return engram_build_identity


def check(owner, tree):
    return bi().compare_build_identity(owner, tree)


def assert_unknown(result):
    assert result.outcome == "unknown"
    assert result.line and "\n" not in result.line
    assert "cannot tell" in result.line.lower()
    assert "restart the owner" in result.line.lower()


def assert_stale(result):
    assert result.outcome == "stale"
    assert result.line and "\n" not in result.line
    assert "different build" in result.line.lower()
    assert "restart the owner" in result.line.lower()


def assert_equal(result):
    assert result.outcome == "equal"
    assert result.line is None


# --- comparison: the ruled cells ----------------------------------------------------------------


def test_a_owner_reply_without_the_fields_is_unknown():
    assert_unknown(check(dict(OLD_REPLY), dict(BOTH)))


def test_b_stamp_differs_is_stale():
    assert_stale(check({"build_stamp": STAMP2, "build_commit": COMMIT}, dict(BOTH)))


def test_c_equal_prints_nothing():
    assert_equal(check({**OLD_REPLY, **BOTH}, dict(BOTH)))


def test_e_stamps_equal_commits_differ_is_stale():
    assert_stale(check({"build_stamp": STAMP, "build_commit": COMMIT2}, dict(BOTH)))


def test_commit_only_on_the_tree_side_is_unknown():
    assert_unknown(check({"build_stamp": STAMP}, dict(BOTH)))


def test_commit_only_on_the_owner_side_is_unknown():
    assert_unknown(check(dict(BOTH), {"build_stamp": STAMP}))


def test_no_commit_on_either_side_and_equal_stamp_is_equal():
    # Accepted limit: stamp-only comparison, so two builds with the same committer second collide.
    assert_equal(check({"build_stamp": STAMP}, {"build_stamp": STAMP}))


def test_stamp_missing_on_the_tree_side_is_unknown():
    assert_unknown(check(dict(BOTH), {"build_commit": COMMIT}))


def test_commits_differ_is_stale_even_when_a_stamp_is_unknown():
    assert_stale(check({"build_commit": COMMIT2}, dict(BOTH)))


def test_stamps_differ_is_stale_even_when_a_commit_is_one_sided():
    assert_stale(check({"build_stamp": STAMP2}, dict(BOTH)))


@pytest.mark.parametrize("reply", [None, "ok", 7, [], [("build_stamp", STAMP)]])
def test_a_reply_that_is_not_a_mapping_is_unknown(reply):
    assert_unknown(check(reply, dict(BOTH)))


# --- comparison: shape refusal (both sides) ------------------------------------------------------

_BAD_STAMPS = {
    "short": "2026121814380",
    "over_long": "202612181438041",
    "very_long": "9" * 100000,
    "letters": "2026121814380x",
    "non_ascii_digits": "２０２６１２１８１４３８０４",
    "arabic_indic_digits": "٢" * 14,
    "trailing_newline": STAMP + "\n",
    "leading_space": " " + STAMP,
    "not_a_str": int(STAMP),
    "none": None,
}
_BAD_COMMITS = {
    "short": "1a2b3c",
    "over_long": "a" * 41,
    "very_long": "a" * 100000,
    "upper": "1A2B3C4D",
    "non_hex": "1a2b3c4z",
    "two_g": "gg1234567",
    "trailing_newline": COMMIT + "\n",
    "non_ascii_digits": "１２３４５６７８",
    "path": "/srv/x/tree",
    "unknown_word": "unknown",
    "not_a_str": 12345678,
    "none": None,
}


@pytest.mark.parametrize("value", list(_BAD_STAMPS.values()), ids=list(_BAD_STAMPS))
def test_d_malformed_stamp_is_unknown_and_never_echoed(value):
    result = check({"build_stamp": value, "build_commit": COMMIT}, dict(BOTH))
    assert_unknown(result)
    if isinstance(value, (str, int)):
        assert str(value).strip() not in result.line


@pytest.mark.parametrize("value", list(_BAD_COMMITS.values()), ids=list(_BAD_COMMITS))
def test_d_malformed_commit_is_unknown_and_never_echoed(value):
    result = check({"build_stamp": STAMP, "build_commit": value}, dict(BOTH))
    assert_unknown(result)
    if isinstance(value, (str, int)) and str(value).strip() != "unknown":
        assert str(value).strip() not in result.line


@pytest.mark.parametrize("value", ["a" * 41, "zz", None])
def test_d_malformed_owner_commit_is_unknown_even_when_the_tree_has_none(value):
    """A sent-but-unusable token is not the same as no token."""
    assert_unknown(check({"build_stamp": STAMP, "build_commit": value}, {"build_stamp": STAMP}))


@pytest.mark.parametrize("value", list(_BAD_STAMPS.values()), ids=list(_BAD_STAMPS))
def test_the_tree_side_gets_the_same_stamp_checks(value):
    assert_unknown(check({"build_stamp": value}, {"build_stamp": value}))


@pytest.mark.parametrize("value", ["a" * 41, COMMIT + "\n", "１２３４５６７８"])
def test_the_tree_side_gets_the_same_commit_checks(value):
    assert_unknown(check({"build_stamp": STAMP, "build_commit": value},
                         {"build_stamp": STAMP, "build_commit": value}))


@pytest.mark.parametrize("commit", ["1a2b3c4", "g1234567", COMMIT, "a" * 40, "g" + "1" * 40])
def test_well_formed_commits_are_accepted(commit):
    side = {"build_stamp": STAMP, "build_commit": commit}
    assert_equal(check(dict(side), dict(side)))


def test_no_line_carries_a_value_or_promises_a_restart():
    for line in (bi().STALE_LINE, bi().UNKNOWN_LINE):
        for raw in (STAMP, STAMP2, COMMIT, COMMIT2, OLD_REPLY["store_path"]):
            assert raw not in line
        low = line.lower()
        assert "will restart" not in low and "automatically" not in low and "by itself" not in low


# --- the installed tree's manifest reader --------------------------------------------------------


def write_manifest(tree: Path, content) -> None:
    path = tree / MANIFEST
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def test_reader_returns_exactly_the_two_tokens(tmp_path):
    write_manifest(tmp_path, {**BOTH, "tier": "dev", "shipped_paths": ["x"], "build_stamp_source": "clock"})
    assert bi().read_manifest_identity(tmp_path) == BOTH


def test_reader_omits_a_malformed_token_and_keeps_the_good_one(tmp_path):
    write_manifest(tmp_path, {"build_stamp": STAMP, "build_commit": "/srv/x"})
    assert bi().read_manifest_identity(tmp_path) == {"build_stamp": STAMP}


def _oversized() -> str:
    return json.dumps({**BOTH, "pad": "x" * (bi().MAX_MANIFEST_BYTES + 1)})


_UNUSABLE = {
    "non_json": lambda t: write_manifest(t, "{not json"),
    "empty": lambda t: write_manifest(t, ""),
    "array": lambda t: write_manifest(t, [BOTH]),
    "string": lambda t: write_manifest(t, json.dumps("x")),
    "not_utf8": lambda t: write_manifest(t, b"\xff\xfe\x00{"),
    "too_deep": lambda t: write_manifest(t, "[" * 200000),
    "oversized": lambda t: write_manifest(t, _oversized()),
    "directory": lambda t: (t / MANIFEST).mkdir(),
    "fifo": lambda t: os.mkfifo(t / MANIFEST),
    "missing": lambda t: None,
}


@pytest.mark.parametrize("kind", list(_UNUSABLE))
def test_reader_gives_nothing_for_an_unusable_manifest(tmp_path, kind):
    _UNUSABLE[kind](tmp_path)
    assert bi().read_manifest_identity(tmp_path) == {}


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a 0000 file")
def test_reader_gives_nothing_for_an_unreadable_manifest(tmp_path):
    write_manifest(tmp_path, BOTH)
    (tmp_path / MANIFEST).chmod(0)
    assert bi().read_manifest_identity(tmp_path) == {}


def test_reader_never_searches_upward(tmp_path):
    write_manifest(tmp_path, BOTH)
    child = tmp_path / "child"
    child.mkdir()
    assert bi().read_manifest_identity(child) == {}


# --- a REAL owner process from a flat tree -------------------------------------------------------

_BASE_KEYS = {"contract_version", "store_path"}


@contextmanager
def real_owner(tmp_path: Path, prepare=None, extra_env=None):
    """`python <flat tree>/engramd_owner.py`, as the other real-process owner tests run it, but from a
    copy of the runtime modules so the manifest can sit beside it. Yields (tree, ping)."""
    tree = tmp_path / "plugin"
    tree.mkdir()
    for module in SRC.glob("*.py"):
        shutil.copy2(module, tree / module.name)
    shutil.copytree(SRC / "tools", tree / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    if prepare:
        prepare(tree)
    home = Path(tempfile.mkdtemp(prefix="bid-"))  # short: AF_UNIX path limits
    seed_current_store(home)
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    env.update({"ENGRAM_HOME": str(home), "ENGRAM_NO_EMBEDDINGS": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(extra_env or {})
    log = home / "owner.err"
    with open(log, "wb") as lf:
        proc = subprocess.Popen([sys.executable, str(tree / "engramd_owner.py")], stdout=subprocess.DEVNULL,
                                stderr=lf, stdin=subprocess.DEVNULL, env=env, cwd=str(home),
                                start_new_session=True)
    try:
        deadline = time.monotonic() + 30.0
        while b"listening on" not in log.read_bytes():
            if proc.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"the owner did not start (rc {proc.poll()}): {log.read_text()[-800:]}")
            time.sleep(0.05)

        def ping() -> dict:
            reply = ec.read("ping", {}, timeout=5.0, socket_path=ec.socket_path_for_home(home))
            assert isinstance(reply, ec.Ok), reply
            return reply.result

        yield tree, ping
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(home, ignore_errors=True)


@requires_supported_owner
def test_real_ping_carries_the_two_tokens_and_nothing_else_new(tmp_path):
    manifest = {**BOTH, "tier": "dev", "host": "h", "path": "/p", "shipped_paths": ["x"]}
    with real_owner(tmp_path, lambda t: write_manifest(t, manifest)) as (_, ping):
        result = ping()
    assert set(result) == _BASE_KEYS | {"build_stamp", "build_commit"}
    assert (result["build_stamp"], result["build_commit"]) == (STAMP, COMMIT)


@requires_supported_owner
def test_real_ping_takes_nothing_from_the_environment(tmp_path):
    env = {"BUILD_STAMP": STAMP, "BUILD_COMMIT": COMMIT, "SOURCE_DATE_EPOCH": "1700000000"}
    with real_owner(tmp_path, extra_env=env) as (_, ping):
        assert set(ping()) == _BASE_KEYS


@requires_supported_owner
@pytest.mark.parametrize("kind", ["missing", "non_json", "array", "too_deep", "oversized", "directory", "fifo"])
def test_real_ping_with_an_unusable_manifest_has_no_key_at_all(tmp_path, kind):
    with real_owner(tmp_path, _UNUSABLE[kind]) as (_, ping):
        assert set(ping()) == _BASE_KEYS


@requires_supported_owner
def test_real_ping_omits_malformed_and_over_long_values(tmp_path):
    bad = {"build_stamp": "9" * 5000, "build_commit": "/srv/x/tree"}
    with real_owner(tmp_path, lambda t: write_manifest(t, bad)) as (_, ping):
        assert set(ping()) == _BASE_KEYS


@requires_supported_owner
def test_real_ping_does_not_follow_a_later_rebuild(tmp_path):
    with real_owner(tmp_path, lambda t: write_manifest(t, BOTH)) as (tree, ping):
        # Rewritten BEFORE the first ping: a read deferred to the first ping would see the new build.
        write_manifest(tree, {"build_stamp": STAMP2, "build_commit": COMMIT2})
        after = ping()
        (tree / MANIFEST).unlink()
        gone = ping()
    assert after == gone
    assert (after["build_stamp"], after["build_commit"]) == (STAMP, COMMIT)


@requires_supported_owner
def test_real_old_tree_to_new_tree_reads_as_stale(tmp_path):
    with real_owner(tmp_path, lambda t: write_manifest(t, BOTH)) as (tree, ping):
        write_manifest(tree, {"build_stamp": STAMP2, "build_commit": COMMIT2})
        assert_stale(check(ping(), bi().read_manifest_identity(tree)))


# --- the manifest writer --------------------------------------------------------------------------


def _build(tmp_path, monkeypatch, version=None):
    from tools.engine import build

    calls = []
    real = build.compute_build_version

    def _compute(*args, **kwargs):
        calls.append(1)
        return version if version is not None else real(*args, **kwargs)

    monkeypatch.setattr(build, "compute_build_version", _compute)
    out = tmp_path / "out"
    build.build_plugin(repo_root=str(REPO_ROOT), plugin_root=str(out), tier="essential")
    manifest = json.loads((out / MANIFEST).read_text(encoding="utf-8"))
    plugin_version = json.loads((out / "plugin.json").read_text(encoding="utf-8"))["version"]
    return out, manifest, plugin_version, len(calls)


@pytest.mark.parametrize("sha", ["1a2b3c4", "1a2b3c4d", "g0149257", "a" * 40])
def test_writer_records_the_sha_segment_of_the_one_build_version(tmp_path, monkeypatch, sha):
    out, manifest, plugin_version, calls = _build(tmp_path, monkeypatch, f"0.1.0-dev.{STAMP}.{sha}")
    assert manifest["build_commit"] == sha
    assert plugin_version.endswith("." + sha)
    assert calls == 1


def test_writer_omits_an_unknown_commit(tmp_path, monkeypatch):
    _, manifest, _, _ = _build(tmp_path, monkeypatch, f"0.1.0-dev.{STAMP}.unknown")
    assert "build_commit" not in manifest
    assert "build_stamp" in manifest


def test_built_tree_reads_back_and_ships_the_module(tmp_path, monkeypatch):
    out, manifest, plugin_version, _ = _build(tmp_path, monkeypatch)
    assert (out / "engram_build_identity.py").is_file()
    assert (out / "engramd_owner.py").is_file()
    expected = {"build_stamp": manifest["build_stamp"]}
    sha = plugin_version.rsplit(".", 1)[1]
    if sha != "unknown":  # a source tree with no git: the key is omitted
        expected["build_commit"] = sha
    assert bi().read_manifest_identity(out) == expected
