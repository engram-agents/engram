"""Contract-first tests for #5202: a "byte-identical to dev" cell must read dev at the
branch's fork point (`git merge-base origin/dev HEAD`), never at the moving tip.

The defect: the drowsiness healthy-path cells loaded dev's copy with
`git show origin/dev:<path>`, so a branch whose tree had not changed went red the day
dev changed that file (a release branch went red when an unrelated PR changed the
banner on dev).

The contract, for the shared helper `_merge_base_ref.merge_base_text` and for the
drowsiness cells that call it:

  C1. On a branch whose tree has not changed, the text the cells compare against does
      not change when origin/dev advances.
  C2. A branch that changes the file still sees the OLD (fork-point) text, so the
      comparison stays red until the author updates the cell on purpose. The helper never
      skips or raises on a change; it only reports where the branch started.
  C3. A checkout with no origin/dev at all keeps today's behaviour: the cell skips, with
      a reason that names origin/dev. (An unrelated history, or a file absent at the fork
      point, skips the same way, each with its own reason.)

Every test builds scratch repos under tmp_path (an `origin/dev` made with
`git update-ref refs/remotes/origin/dev`); no network, no dependence on this repo's refs.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

import _merge_base_ref as mbr

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_HOOK_REL = "src/engram/hooks/claude"
_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")


def _git(repo: Path, *args: str) -> str:
    import os
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       env={**os.environ, **_ENV})
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def _commit(repo: Path, rel: str, text: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path, rel: str, text: str, *, name: str = "scratch") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    base = _commit(repo, rel, text, "base")
    _git(repo, "update-ref", "refs/remotes/origin/dev", base)
    return repo


def _advance_dev(repo: Path, rel: str, text: str) -> None:
    """Move origin/dev forward by one commit that rewrites `rel`, leaving HEAD alone."""
    head = _git(repo, "rev-parse", "HEAD")
    dev = _git(repo, "rev-parse", "refs/remotes/origin/dev")
    _git(repo, "checkout", "-q", "--detach", dev)
    new = _commit(repo, rel, text, "dev moves")
    _git(repo, "update-ref", "refs/remotes/origin/dev", new)
    _git(repo, "checkout", "-q", head)


REL = "banner.txt"


# ---------------------------------------------------------------- C1
def test_c1_text_does_not_change_when_origin_dev_advances(tmp_path):
    repo = _repo(tmp_path, REL, "banner v1\n")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "other.txt", "unrelated\n", "branch work, banner untouched")
    before = mbr.merge_base_text(repo, REL)
    _advance_dev(repo, REL, "banner v2 (dev changed it)\n")
    assert _git(repo, "show", f"origin/dev:{REL}") == "banner v2 (dev changed it)"  # dev did move
    after = mbr.merge_base_text(repo, REL)
    assert before == after == "banner v1\n"


# ---------------------------------------------------------------- C2
def test_c2_a_branch_that_changes_the_file_still_sees_the_fork_point_text(tmp_path):
    repo = _repo(tmp_path, REL, "banner v1\n")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, REL, "banner v3 (this PR)\n", "the PR changes the banner")
    got = mbr.merge_base_text(repo, REL)          # must neither skip nor raise
    assert got == "banner v1\n"
    assert got != (repo / REL).read_text(), "the comparison must be able to go red"
    _advance_dev(repo, REL, "banner v2 (dev changed it)\n")
    assert mbr.merge_base_text(repo, REL) == "banner v1\n"


def test_c2_ancestor_head_is_vacuous_not_a_skip_when_asked_not_to_skip(tmp_path):
    # HEAD is contained in origin/dev: the merge-base is HEAD itself. The cells that also
    # assert things about the tree itself (prefix, no stamp, nothing on stderr) must still
    # run there, so they ask for skip_if_ancestor=False and get HEAD's own text.
    repo = _repo(tmp_path, REL, "banner v1\n")
    _advance_dev(repo, REL, "banner v2\n")
    assert mbr.merge_base_text(repo, REL, skip_if_ancestor=False) == "banner v1\n"
    with pytest.raises(mbr.ReferenceUnavailable, match="already contained in origin/dev"):
        mbr.merge_base_text(repo, REL)            # the default keeps the two older copies' skip


# ---------------------------------------------------------------- C3
def test_c3_no_origin_dev_is_a_skip_with_a_reason_that_names_it(tmp_path):
    repo = _repo(tmp_path, REL, "banner v1\n")
    _git(repo, "update-ref", "-d", "refs/remotes/origin/dev")
    with pytest.raises(mbr.ReferenceUnavailable, match="origin/dev not available"):
        mbr.merge_base_text(repo, REL)
    with pytest.raises(pytest.skip.Exception) as e:
        mbr.merge_base_text_or_skip(repo, REL)
    assert "origin/dev not available" in str(e.value)


def test_c3_unrelated_history_and_absent_file_skip_with_their_own_reasons(tmp_path):
    repo = _repo(tmp_path, REL, "banner v1\n")
    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    _commit(repo, "x.txt", "x\n", "unrelated root")
    with pytest.raises(mbr.ReferenceUnavailable, match="no merge-base"):
        mbr.merge_base_text(repo, REL)
    repo2 = _repo(tmp_path, REL, "banner v1\n", name="scratch2")
    _git(repo2, "checkout", "-q", "-b", "feature")
    _commit(repo2, "other.txt", "o\n", "work")
    with pytest.raises(mbr.ReferenceUnavailable, match="not present at merge-base"):
        mbr.merge_base_text(repo2, "missing.txt")


# ------------------------------------------------ the drowsiness cells' own loader
def _hooks_repo(tmp_path: Path, marker: str) -> Path:
    """A scratch repo whose merge-base carries the real context_tracker.py + _hooklib.py
    plus `marker` as a module constant."""
    repo = tmp_path / "hooks_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    d = repo / _HOOK_REL
    d.mkdir(parents=True)
    for name in ("context_tracker.py", "_hooklib.py"):
        shutil.copy2(PROJECT_ROOT / _HOOK_REL / name, d / name)
    (d / "context_tracker.py").write_text(
        (d / "context_tracker.py").read_text() + f"\nDEV_MARKER_5202 = {marker!r}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/dev", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "other.txt", "work\n", "branch work")
    return repo


def test_drowsiness_loader_reads_the_fork_point_not_the_tip(tmp_path, monkeypatch):
    import test_drowsiness_unknown_3521 as dz
    repo = _hooks_repo(tmp_path, "fork-point")
    home = dz._home(tmp_path)
    _advance_dev(repo, f"{_HOOK_REL}/context_tracker.py",
                 (repo / _HOOK_REL / "context_tracker.py").read_text() + "\nDEV_MARKER_5202 = 'tip'\n")
    mod = dz._dev_ct(tmp_path, home, monkeypatch, repo=repo)
    assert mod.DEV_MARKER_5202 == "fork-point"


def test_drowsiness_loader_skips_without_origin_dev(tmp_path, monkeypatch):
    import test_drowsiness_unknown_3521 as dz
    repo = _hooks_repo(tmp_path, "fork-point")
    _git(repo, "update-ref", "-d", "refs/remotes/origin/dev")
    with pytest.raises(pytest.skip.Exception) as e:
        dz._dev_ct(tmp_path, dz._home(tmp_path), monkeypatch, repo=repo)
    assert "origin/dev not available" in str(e.value)
