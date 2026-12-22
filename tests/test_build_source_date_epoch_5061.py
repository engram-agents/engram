"""#5061: the build honours SOURCE_DATE_EPOCH so a tag builds byte-identically.

One test group per contract clause:
  1. set to integer Unix seconds -> deterministic UTC stamp
  2. unset -> the clock, as before
  3. set but bad (unparseable, empty, negative, out of range) -> loud refusal,
     never a clock fallback
  4. the build manifest records build_stamp and build_stamp_source
  5. the short sha still follows the stamp
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAR = "SOURCE_DATE_EPOCH"
STAMP_FORMAT = "%Y%m%d%H%M%S"


def _clock_stamp():
    return datetime.now(tz=timezone.utc).strftime(STAMP_FORMAT)


def _wait_past(stamp, limit=10.0):
    """Wait until the wall clock is at least 2 seconds past ``stamp``.

    A fixed sleep is not enough: ``time.sleep`` follows the monotonic clock,
    the stamp follows the wall clock, and time sync can step the wall clock
    back. The margin is 2 seconds, not 1, so that a one-second step back after
    this returns still leaves the next stamp later than ``stamp``.
    """
    first = datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=timezone.utc)
    target = (first + timedelta(seconds=2)).strftime(STAMP_FORMAT)
    deadline = time.monotonic() + limit
    while _clock_stamp() < target:
        if time.monotonic() >= deadline:
            pytest.fail(
                f"wall clock did not reach {target} within {limit} s "
                f"(it reads {_clock_stamp()})"
            )
        time.sleep(0.05)


def _cbv():
    from tools.engine.build import compute_build_version
    return compute_build_version


@pytest.fixture
def git_repo(tmp_path):
    """A tiny real git repo, so the sha component is a real short sha."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    (repo / "f").write_text("x")
    subprocess.run(["git", "add", "f"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=repo, check=True, env=env)
    return str(repo)


# ---- clause 1 --------------------------------------------------------------


def test_set_integer_gives_utc_stamp(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "1700000000")
    v = _cbv()(str(tmp_path), "0.1.0")
    assert v.startswith("0.1.0-dev.20231114221320."), v


def test_stamp_is_utc_under_a_non_utc_zone(monkeypatch, tmp_path):
    """The stamp is UTC whatever the host's zone; on a UTC runner the cell
    above cannot tell UTC from local time, so pin a zone that differs."""
    monkeypatch.setenv(VAR, "1700000000")
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        v = _cbv()(str(tmp_path), "0.1.0")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert v.startswith("0.1.0-dev.20231114221320."), v


def test_set_same_value_twice_is_identical_across_seconds(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "1700000000")
    a = _cbv()(str(tmp_path), "0.1.0")
    _wait_past(_clock_stamp())
    b = _cbv()(str(tmp_path), "0.1.0")
    assert a == b


def test_set_zero_is_accepted(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "0")
    assert _cbv()(str(tmp_path), "0.1.0").startswith("0.1.0-dev.19700101000000.")


def test_set_value_is_stripped_of_outer_whitespace(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, " 1700000000\n")
    assert _cbv()(str(tmp_path), "0.1.0").startswith("0.1.0-dev.20231114221320.")


@pytest.mark.parametrize("bad", ["+1700000000", "1700 000000", "1_000", "１７００"])
def test_plus_inner_whitespace_underscore_unicode_digits_refuse(monkeypatch, tmp_path, bad):
    monkeypatch.setenv(VAR, bad)
    with pytest.raises(RuntimeError) as ei:
        _cbv()(str(tmp_path), "0.1.0")
    assert VAR in str(ei.value)


# ---- clause 2 --------------------------------------------------------------


def test_unset_uses_clock_and_seconds_apart_differ(monkeypatch, tmp_path):
    monkeypatch.delenv(VAR, raising=False)
    a = _cbv()(str(tmp_path), "0.1.0")
    _wait_past(a.split("-dev.")[1][:14])
    b = _cbv()(str(tmp_path), "0.1.0")
    assert a != b
    assert re.match(r"^0\.1\.0-dev\.\d{14}\.", a)
    # the clock, not the epoch: a current-era stamp
    assert int(a.split("-dev.")[1][:4]) >= 2025


# ---- clause 3 --------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["abc", "1.5", "", "   ", "-1", "99999999999999999999", "253402300800"],
)
def test_bad_value_refuses_naming_variable_and_value(monkeypatch, tmp_path, bad):
    monkeypatch.setenv(VAR, bad)
    with pytest.raises(RuntimeError) as ei:
        _cbv()(str(tmp_path), "0.1.0")
    msg = str(ei.value)
    assert VAR in msg
    assert repr(bad) in msg


def test_over_long_integer_refuses_naming_variable(monkeypatch, tmp_path):
    """Past Python's int-string digit limit (4300), int() itself raises; that
    must still be the named refusal, not an escape to the generic handler."""
    monkeypatch.setenv(VAR, "9" * 5000)
    with pytest.raises(RuntimeError) as ei:
        _cbv()(str(tmp_path), "0.1.0")
    msg = str(ei.value)
    assert VAR in msg
    # The value is clipped in the message: its length is named, not the digits.
    assert "(5000 characters)" in msg
    assert "9" * 65 not in msg


def _minimal_cli_repo(tmp_path):
    (tmp_path / "src" / "engram").mkdir(parents=True)
    (tmp_path / "src" / "engram" / "server.py").write_text("")
    (tmp_path / "src" / "build" / "packaging").mkdir(parents=True)
    (tmp_path / "src" / "build" / "packaging" / "tiers.json").write_text(json.dumps({
        "schema_version": 1, "default_tier": "convenience",
        "depth_tiers": {"essential": 1, "convenience": 2, "dev": 3},
        "mechanisms": {}, "excluded": [], "repo_only": [], "build_inputs": [],
    }))
    (tmp_path / "plugin.json").write_text(json.dumps({"version": "0.1.0"}))


def _run_cli(monkeypatch, tmp_path):
    import subprocess as _sp
    from tools.engine.cli import build_command

    def _fake_run(cmd, **kwargs):
        out = "dev\n" if cmd[:2] == ["git", "branch"] else ""
        return _sp.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(_sp, "run", _fake_run)
    monkeypatch.chdir(tmp_path)
    return build_command(["--allow-untagged"])


def test_cli_exits_nonzero_on_bad_value_with_message(monkeypatch, tmp_path, capsys):
    _minimal_cli_repo(tmp_path)
    monkeypatch.setenv(VAR, "abc")
    rc = _run_cli(monkeypatch, tmp_path)
    err = capsys.readouterr().err
    assert rc == 1
    assert VAR in err and "abc" in err


def test_cli_good_value_does_not_hit_the_refusal(monkeypatch, tmp_path, capsys):
    """Control: the refusal cell above is not just 'the minimal repo always fails'."""
    _minimal_cli_repo(tmp_path)
    monkeypatch.setenv(VAR, "1700000000")
    _run_cli(monkeypatch, tmp_path)
    assert VAR not in capsys.readouterr().err


# ---- clause 4 --------------------------------------------------------------


def _build_real(tmp_path, name):
    from tools.engine.build import build_plugin
    out = tmp_path / name
    build_plugin(repo_root=REPO_ROOT, plugin_root=str(out), tier="essential")
    with open(out / ".engram-build-manifest.json", encoding="utf-8") as f:
        return json.load(f)


def test_manifest_records_epoch_stamp_and_source(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "1700000000")
    m = _build_real(tmp_path, "a")
    assert m["build_stamp"] == "20231114221320"
    assert m["build_stamp_source"] == VAR


def test_manifest_records_clock_source_when_unset(monkeypatch, tmp_path):
    monkeypatch.delenv(VAR, raising=False)
    m = _build_real(tmp_path, "a")
    assert re.fullmatch(r"\d{14}", m["build_stamp"])
    assert m["build_stamp_source"] == "clock"


def test_manifest_stamp_matches_version_in_plugin_json(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "1700000000")
    _build_real(tmp_path, "a")
    with open(tmp_path / "a" / "plugin.json", encoding="utf-8") as f:
        assert "-dev.20231114221320." in json.load(f)["version"]


# ---- clause 5 --------------------------------------------------------------


def test_short_sha_still_follows_stamp(monkeypatch, git_repo):
    monkeypatch.setenv(VAR, "1700000000")
    v = _cbv()(git_repo, "0.1.0")
    head = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=git_repo, text=True
    ).strip()
    if head.isdigit():
        head = "g" + head
    assert v == f"0.1.0-dev.20231114221320.{head}"


# ---- end to end: the purpose of the whole change ---------------------------


def _selfreload_tree_digest():
    """The merged #4327 helper's tree_digest, loaded by file path (its directory
    name has a hyphen, and no sys.path entry is needed)."""
    import importlib.util
    path = os.path.join(REPO_ROOT, "tools", "engram-selfreload", "bin", "selfreload_check.py")
    spec = importlib.util.spec_from_file_location("selfreload_check_5061", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.tree_digest


def test_two_builds_same_epoch_have_equal_tree_digest_unset_differs(monkeypatch, tmp_path):
    digest = _selfreload_tree_digest()

    monkeypatch.setenv(VAR, "1700000000")
    _build_real(tmp_path, "a")
    _wait_past(_clock_stamp())  # a clock read anywhere in the build would now differ
    _build_real(tmp_path, "b")
    assert digest(str(tmp_path / "a")) == digest(str(tmp_path / "b"))

    # Control: with the variable unset, the same helper says the roots differ.
    monkeypatch.delenv(VAR, raising=False)
    c = _build_real(tmp_path, "c")
    _wait_past(c["build_stamp"])
    _build_real(tmp_path, "d")
    assert digest(str(tmp_path / "c")) != digest(str(tmp_path / "d"))
