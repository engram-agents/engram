"""Read a file as dev had it when this branch forked, never at dev's moving tip (#5202).

A "byte-identical to dev" cell compares the working tree against dev's copy. Reading that
copy with `git show origin/dev:<path>` makes the verdict depend on the day the cell runs: a
branch whose tree did not change goes red the moment an unrelated PR changes the file on
dev. `git merge-base origin/dev HEAD` is the commit this branch started from; a branch that
leaves the file alone compares equal on any day, and a branch that changes it still
compares different until its author updates the cell on purpose.

`merge_base_text` raises `ReferenceUnavailable` (reason in the message) when there is
nothing to compare against; `merge_base_text_or_skip` turns that into `pytest.skip`.
`skip_if_ancestor` (default True: the older copies' behaviour) skips when HEAD is already
inside the ref, where the merge-base is HEAD itself and the comparison is vacuous. A cell
that ALSO asserts things about the tree on its own (a prefix, no stamp, nothing on stderr)
passes False, so those assertions still run on dev and on a branch dev has absorbed.
"""

import subprocess

import pytest


class ReferenceUnavailable(Exception):
    """There is no dev copy to compare against; the message says why."""


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=60)


def merge_base_sha(repo, ref: str = "origin/dev", *, skip_if_ancestor: bool = True) -> str:
    if _git(repo, "rev-parse", "--verify", ref).returncode != 0:
        raise ReferenceUnavailable(f"{ref} not available in this checkout")
    if skip_if_ancestor and _git(repo, "merge-base", "--is-ancestor", "HEAD", ref).returncode == 0:
        raise ReferenceUnavailable(f"HEAD is already contained in {ref}: no change to compare")
    mb = _git(repo, "merge-base", ref, "HEAD")
    if mb.returncode != 0 or not mb.stdout.strip():
        raise ReferenceUnavailable(f"no merge-base with {ref}")
    return mb.stdout.strip()


def merge_base_text(repo, rel: str, ref: str = "origin/dev", *,
                    skip_if_ancestor: bool = True) -> str:
    """`rel` as it is at `git merge-base <ref> HEAD` in `repo`."""
    sha = merge_base_sha(repo, ref, skip_if_ancestor=skip_if_ancestor)
    show = _git(repo, "show", f"{sha}:{rel}")
    if show.returncode != 0:
        raise ReferenceUnavailable(f"{rel} not present at merge-base")
    return show.stdout


def merge_base_text_or_skip(repo, rel: str, ref: str = "origin/dev", *,
                            skip_if_ancestor: bool = True) -> str:
    try:
        return merge_base_text(repo, rel, ref, skip_if_ancestor=skip_if_ancestor)
    except ReferenceUnavailable as e:
        pytest.skip(str(e))
