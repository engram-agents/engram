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
  H10. A `.git` that is not a repository (an empty directory): `GitUnusable`, not a skip, not a fail.
  H11. A full clone where the ref resolves to something that is not a commit (a blob id): the
      same failure as a missing ref. The pin must name a commit.
  H12. `show_at_ref(repo, ref, rel, pinned_by=...)` on a full clone where the ref resolves and the
      path exists at it: returns the file's text at THAT commit (not the working tree's).
  H13. The ref resolves but the path does not exist at it: FAILS naming the pin, the ref and the path
      (a broken pin, whatever the clone's depth: the commit is present, so absence is not shallowness).
  H14. The file exists at the commit but is empty: FAILS (an empty baseline is never returned).
  H15. The ref does not resolve: `show_at_ref` gives the same outcome as `require_ref` (fail in a
      full clone, skip saying "shallow" in a shallow one).
  H16. A linked worktree (`.git` is a FILE, not a directory) is a repository like any other: it is
      "full" and a missing ref FAILS there; it is never "no-git".
  H17. A ref git cannot evaluate at all (rc 128, e.g. `HEAD@{9999}`): `GitUnusable`, not a fail and
      not a skip. rc 1 means "does not resolve"; any other rc means git itself is unusable.
"""

import os
import subprocess
from pathlib import Path

import pytest

import _pinned_ref as pr

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
# Built, not written as a literal: a 40-hex literal that resolves nowhere is exactly what
# test_full_length_hashes_resolve exists to flag.
MISSING_SHA = "0123456789abcdef" * 2 + "01234567"
PIN = "tests/test_example.py::BASE_REF"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                       env={**os.environ, **_ENV})
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def _outcome(repo: Path, ref: str):
    """What `require_ref` did: the exception it raised (pytest's skip and fail derive from
    BaseException), or None when it returned. Captured as a VALUE so that a mutation which
    swaps skip for fail turns an assertion red instead of turning the cell into a skip."""
    try:
        pr.require_ref(repo, ref, pinned_by=PIN)
    except BaseException as exc:  # noqa: BLE001 -- see the docstring
        return exc
    return None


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
    assert _outcome(repo, first) is None
    assert _outcome(repo, tip) is None


def test_h2_full_clone_missing_commit_fails_and_names_the_pin_and_the_ref(full):
    repo, _first, _tip = full
    out = _outcome(repo, MISSING_SHA)
    assert isinstance(out, pytest.fail.Exception), repr(out)
    assert PIN in str(out) and MISSING_SHA in str(out)


def test_h3_full_clone_missing_tag_fails(full):
    repo, _first, _tip = full
    out = _outcome(repo, "v9.9.9-no-such-tag")
    assert isinstance(out, pytest.fail.Exception), repr(out)
    assert "v9.9.9-no-such-tag" in str(out)


def test_h4_shallow_clone_missing_ref_skips_and_says_shallow(shallow):
    repo, first, _tip = shallow
    out = _outcome(repo, first)
    assert isinstance(out, pytest.skip.Exception), repr(out)
    assert "shallow" in str(out).lower()
    assert PIN in str(out) and first in str(out)


def test_h5_shallow_clone_present_ref_returns_none(shallow):
    repo, _first, tip = shallow
    assert _outcome(repo, tip) is None


def test_h6_no_dot_git_skips_and_says_no_git_history(tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    (d / "x.txt").write_text("x\n")
    out = _outcome(d, MISSING_SHA)
    assert isinstance(out, pytest.skip.Exception), repr(out)
    assert "no git history" in str(out).lower()
    assert PIN in str(out)


def test_h7_git_not_runnable_raises_and_is_neither_skip_nor_pass(full, monkeypatch):
    repo, first, _tip = full
    monkeypatch.setenv("PATH", "")
    out = _outcome(repo, first)
    assert isinstance(out, pr.GitUnusable), repr(out)
    assert PIN in str(out), "the message still names the pin"


def test_h8_repo_state_names_the_three_kinds(full, shallow, tmp_path):
    assert pr.repo_state(full[0]) == "full"
    assert pr.repo_state(shallow[0]) == "shallow"
    plain = tmp_path / "plain2"
    plain.mkdir()
    assert pr.repo_state(plain) == "no-git"


def test_h9_the_two_outcomes_are_different_types(full, shallow):
    in_full = _outcome(full[0], MISSING_SHA)
    in_shallow = _outcome(shallow[0], shallow[1])
    assert type(in_full) is not type(in_shallow)
    assert isinstance(in_full, pytest.fail.Exception), repr(in_full)
    assert isinstance(in_shallow, pytest.skip.Exception), repr(in_shallow)


def test_h10_dot_git_that_is_not_a_repository_raises_git_unusable(tmp_path):
    d = tmp_path / "broken"
    (d / ".git").mkdir(parents=True)
    out = _outcome(d, MISSING_SHA)
    assert isinstance(out, pr.GitUnusable), repr(out)
    assert PIN in str(out)


def test_h11_a_blob_id_is_not_a_commit_and_fails(full):
    repo, _first, _tip = full
    blob = _git(repo, "rev-parse", "HEAD:a.txt")
    out = _outcome(repo, blob)
    assert isinstance(out, pytest.fail.Exception), repr(out)
    assert blob in str(out)


def _show(repo, ref, rel):
    try:
        return pr.show_at_ref(repo, ref, rel, pinned_by=PIN)
    except BaseException as exc:  # noqa: BLE001 -- see _outcome
        return exc


def test_h12_show_at_ref_returns_the_text_at_that_commit(full):
    repo, first, tip = full
    assert _show(repo, first, "a.txt") == "one\n"
    assert _show(repo, tip, "a.txt") == "two\n"


def test_h13_path_absent_at_a_resolving_ref_fails_naming_pin_ref_and_path(full):
    repo, first, _tip = full
    out = _show(repo, first, "no/such/file.py")
    assert isinstance(out, pytest.fail.Exception), repr(out)
    assert PIN in str(out) and first in str(out) and "no/such/file.py" in str(out)


def test_h13b_path_absent_in_a_shallow_clone_whose_commit_is_present_still_fails(shallow):
    repo, _first, tip = shallow
    out = _show(repo, tip, "no/such/file.py")
    assert isinstance(out, pytest.fail.Exception), repr(out)


def test_h14_an_empty_file_at_the_commit_fails_and_is_not_returned(tmp_path):
    repo = tmp_path / "emptyfile"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "e.txt").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "empty")
    sha = _git(repo, "rev-parse", "HEAD")
    out = _show(repo, sha, "e.txt")
    assert isinstance(out, pytest.fail.Exception), repr(out)


def test_h15_show_at_ref_with_a_missing_ref_matches_require_ref(full, shallow):
    full_out = _show(full[0], MISSING_SHA, "a.txt")
    assert isinstance(full_out, pytest.fail.Exception), repr(full_out)
    shallow_out = _show(shallow[0], shallow[1], "a.txt")
    assert isinstance(shallow_out, pytest.skip.Exception), repr(shallow_out)
    assert "shallow" in str(shallow_out).lower()


def test_h16_a_linked_worktree_is_full_and_a_missing_ref_fails_there(full, tmp_path):
    repo, _first, _tip = full
    wt = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt))
    assert (wt / ".git").is_file()
    assert pr.repo_state(wt) == "full"
    out = _outcome(wt, MISSING_SHA)
    assert isinstance(out, pytest.fail.Exception), repr(out)


def test_h17_a_ref_git_cannot_evaluate_is_git_unusable_not_a_fail_or_skip(full):
    repo, _first, _tip = full
    out = _outcome(repo, "HEAD@{9999}")
    assert isinstance(out, pr.GitUnusable), repr(out)
    assert PIN in str(out)
