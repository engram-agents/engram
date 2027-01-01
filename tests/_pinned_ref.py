"""#4591 -- one shared answer to "this test pins a commit or tag: what if it does not resolve?".

Several tests compare the current code with an earlier commit pinned as a constant. When
git cannot find that ref, the answer depends on WHY it is missing:

  - a FULL clone (a `.git` that is not shallow): the pin itself is broken. The test FAILS and
    names where the pin is and which ref it holds. A skip here shows up green and hides the break.
  - a SHALLOW clone: an object absent from it proves nothing. The test SKIPS, and the reason
    says "shallow".
  - NO `.git` at the repository root (a source tree without history): nothing to resolve
    against. The test SKIPS, and the reason says "no git history".
  - git itself cannot be run, or its answer is not one of the two we understand: the helper
    RAISES. An instrument failure is never a skip.

Contract and cells: tests/test_pinned_ref_4591.py.
"""

import subprocess
from pathlib import Path

import pytest


class GitUnusable(RuntimeError):
    """git could not be run, or answered something the helper does not understand."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitUnusable(f"git could not be run in {repo}: {exc}") from exc


def repo_state(repo: Path) -> str:
    """Return "full", "shallow" or "no-git" for the repository root `repo`.

    "no-git" means no `.git` at `repo` itself (a source tree without history). Anything git
    answers other than true/false raises GitUnusable.
    """
    repo = Path(repo)
    if not (repo / ".git").exists():
        return "no-git"
    r = _git(repo, "rev-parse", "--is-shallow-repository")
    answer = r.stdout.strip()
    if r.returncode != 0 or answer not in ("true", "false"):
        raise GitUnusable(
            f"git rev-parse --is-shallow-repository in {repo} gave rc={r.returncode} "
            f"stdout={answer!r} stderr={r.stderr.strip()[:120]!r}")
    return "shallow" if answer == "true" else "full"


def require_ref(repo: Path, ref: str, *, pinned_by: str) -> None:
    """Return None when `ref` resolves to a commit in `repo`.

    When it does not: fail (full clone), skip (shallow clone or no .git), or raise GitUnusable
    (git cannot be used). `pinned_by` names the pin, e.g. "tests/test_x.py::BASE_REF", and goes
    into every message.
    """
    repo = Path(repo)
    try:
        state = repo_state(repo)
        if state == "no-git":
            pytest.skip(f"{pinned_by}: no git history at {repo}, so pinned ref {ref} cannot be resolved")
        r = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except GitUnusable as exc:
        raise GitUnusable(f"{pinned_by}: {exc}") from exc
    if r.returncode == 0:
        return None
    if r.returncode != 1:
        raise GitUnusable(f"{pinned_by}: git rev-parse {ref} gave rc={r.returncode} stderr={r.stderr.strip()[:120]!r}")
    if state == "shallow":
        pytest.skip(f"{pinned_by}: pinned ref {ref} is not in this shallow clone; an absent object proves nothing here")
    pytest.fail(f"{pinned_by}: pinned ref {ref} does not resolve in a full clone, so the pin itself is broken", pytrace=False)


def show_at_ref(repo: Path, ref: str, rel: str, *, pinned_by: str) -> str:
    """Return the text of `rel` at commit `ref` (what `git show <ref>:<rel>` prints).

    The ref is first decided by `require_ref` (fail in a full clone, skip in a shallow clone or
    with no .git, GitUnusable when git cannot be used). Once the commit is known to be present,
    a path that is absent at it, or empty, is a broken pin and FAILS: the commit is here, so the
    absence is not shallowness.
    """
    require_ref(repo, ref, pinned_by=pinned_by)
    r = _git(Path(repo), "show", f"{ref}:{rel}")
    if r.returncode != 0:
        pytest.fail(f"{pinned_by}: pinned ref {ref} resolves but has no file {rel}: {r.stderr.strip()[:120]}", pytrace=False)
    if not r.stdout:
        pytest.fail(f"{pinned_by}: {rel} is empty at pinned ref {ref}; an empty baseline would compare against nothing", pytrace=False)
    return r.stdout
