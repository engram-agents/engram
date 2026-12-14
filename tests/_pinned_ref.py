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

This stub carries the signatures only; the behaviour lands in the next commit (contract-first).
"""

from pathlib import Path


class GitUnusable(RuntimeError):
    """git could not be run, or answered something the helper does not understand."""


def repo_state(repo: Path) -> str:
    """Return "full", "shallow" or "no-git" for the repository root `repo`."""
    raise NotImplementedError("#4591: behaviour not written yet")


def require_ref(repo: Path, ref: str, *, pinned_by: str) -> None:
    """Return None when `ref` resolves to a commit in `repo`.

    When it does not: fail (full clone), skip (shallow clone or no .git), or raise (git unusable).
    `pinned_by` names the pin, e.g. "tests/test_x.py::BASE_REF", and goes into the message.
    """
    raise NotImplementedError("#4591: behaviour not written yet")
