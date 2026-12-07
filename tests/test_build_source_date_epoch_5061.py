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

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAR = "SOURCE_DATE_EPOCH"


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


def test_set_same_value_twice_is_identical_across_seconds(monkeypatch, tmp_path):
    monkeypatch.setenv(VAR, "1700000000")
    a = _cbv()(str(tmp_path), "0.1.0")
    time.sleep(1.1)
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
    time.sleep(1.1)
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
