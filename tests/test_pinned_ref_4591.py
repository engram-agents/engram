"""#4591 -- the shared helper for a test that pins a commit or tag (tests/_pinned_ref.py).

Contract (each clause is a cell below; every repository is a scratch repository built here,
no network, no dependence on this repository's refs):

  H1. A full clone where the pinned ref resolves: `require_ref` returns None (no skip, no fail).
  H2. A full clone where the ref is a commit id that does not exist: the call FAILS, and the
      message names the pin (`pinned_by`) and the ref.
  H3. A full clone where the ref is a TAG name that does not exist: the same failure (the
      guard in test_full_length_hashes_resolve cannot see tag names; this one can).
  H4. A shallow clone where the ref does not resolve: the call SKIPS, and the reason says "shallow".
  H5. A shallow clone where the ref does resolve: returns None.
  H6. A directory with no `.git` at its root: the call SKIPS, and the reason says "no git history".
  H7. git cannot be run (empty PATH): the call raises `GitUnusable` (a RuntimeError), naming the pin.
      It is never a skip and never a pass.
  H8. `repo_state` answers "full", "shallow" and "no-git" for the three kinds of directory.
  H9. A skip in a shallow clone and a failure in a full clone are different exception types:
      the helper never turns one into the other.
"""

import os
import subprocess
from pathlib import Path

import pytest

import _pinned_ref as pr

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
MISSING_SHA = "0123456789abcdef0123456789abcdef01234567"
PIN = "tests/test_example.py::BASE_REF"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                       env={**os.environ, **_ENV})
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.fixture
def full(tmp_path):
    """A full repository with two commits; returns (path, first_sha, tip_sha)."""
    repo = tmp_path / "full"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n")
    _git(repo, "commit", "-q", "-am", "two")
    return repo, first, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def shallow(tmp_path, full):
    """A depth-1 clone of `full`: holds the tip, not the first commit."""
    src, first, tip = full
    dst = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{src}", str(dst)],
                   check=True, capture_output=True, env={**os.environ, **_ENV})
    return dst, first, tip


def test_h1_full_clone_resolving_ref_returns_none(full):
    repo, first, tip = full
    assert pr.require_ref(repo, first, pinned_by=PIN) is None
    assert pr.require_ref(repo, tip, pinned_by=PIN) is None


def test_h2_full_clone_missing_commit_fails_and_names_the_pin_and_the_ref(full):
    repo, _first, _tip = full
    with pytest.raises(pytest.fail.Exception) as e:
        pr.require_ref(repo, MISSING_SHA, pinned_by=PIN)
    assert PIN in str(e.value) and MISSING_SHA in str(e.value)


def test_h3_full_clone_missing_tag_fails(full):
    repo, _first, _tip = full
    with pytest.raises(pytest.fail.Exception) as e:
        pr.require_ref(repo, "v9.9.9-no-such-tag", pinned_by=PIN)
    assert "v9.9.9-no-such-tag" in str(e.value)


def test_h4_shallow_clone_missing_ref_skips_and_says_shallow(shallow):
    repo, first, _tip = shallow
    with pytest.raises(pytest.skip.Exception) as e:
        pr.require_ref(repo, first, pinned_by=PIN)
    assert "shallow" in str(e.value).lower()


def test_h5_shallow_clone_present_ref_returns_none(shallow):
    repo, _first, tip = shallow
    assert pr.require_ref(repo, tip, pinned_by=PIN) is None


def test_h6_no_dot_git_skips_and_says_no_git_history(tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    (d / "x.txt").write_text("x\n")
    with pytest.raises(pytest.skip.Exception) as e:
        pr.require_ref(d, MISSING_SHA, pinned_by=PIN)
    assert "no git history" in str(e.value).lower()


def test_h7_git_not_runnable_raises_and_is_neither_skip_nor_pass(full, monkeypatch):
    repo, first, _tip = full
    monkeypatch.setenv("PATH", "")
    with pytest.raises(pr.GitUnusable) as e:
        pr.require_ref(repo, first, pinned_by=PIN)
    assert PIN in str(e.value), "the message still names the pin"


def test_h8_repo_state_names_the_three_kinds(full, shallow, tmp_path):
    assert pr.repo_state(full[0]) == "full"
    assert pr.repo_state(shallow[0]) == "shallow"
    plain = tmp_path / "plain2"
    plain.mkdir()
    assert pr.repo_state(plain) == "no-git"


def test_h9_the_two_outcomes_are_different_types(full, shallow):
    with pytest.raises(BaseException) as in_full:
        pr.require_ref(full[0], MISSING_SHA, pinned_by=PIN)
    with pytest.raises(BaseException) as in_shallow:
        pr.require_ref(shallow[0], shallow[1], pinned_by=PIN)
    assert type(in_full.value) is not type(in_shallow.value)
    assert isinstance(in_full.value, pytest.fail.Exception)
    assert isinstance(in_shallow.value, pytest.skip.Exception)
