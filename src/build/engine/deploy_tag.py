"""src.build.engine.deploy_tag — the shared deploy-tag predicate (#3092).

One Python predicate, called by BOTH the engine (flows.py's
``_apply_marketplace_rebuilt`` and cli.py's ``build_command``) AND
``tools/install-local-marketplace.sh`` (via a ``python3 -c`` one-liner), so
the two paths cannot drift on what counts as "a deployable tag at HEAD"
ever again. Before this module existed, the shell script enforced "refuse
an untagged HEAD unless --allow-untagged" (#2586/#2711) while the engine
enforced nothing of the kind — an untagged ``dev`` tip could upgrade fine
through the engine while the shell script would have refused it.

Design decision (do not re-derive — this is the resolved ambiguity from
issue #3092): ``deployable_tag_at()`` is a PURE, network-free,
unit-testable function. It reads local git state only (current tags,
current ``origin/dev``/``origin/main`` refs) and performs NO fetching.
Fetching stays a separate concern from this pure predicate. The shared
``refresh_and_check_deployable_tag_at()`` wrapper owns bounded refresh for
every caller, including the shell script. This keeps the predicate itself
simple to test without network mocking.

``refresh_and_check_deployable_tag_at()`` is the convenience wrapper every
engine and shell call site uses. It owns a private POSIX process group for a
bounded fetch and falls through to the pure predicate regardless of whether
the fetch succeeded.  A failed refresh therefore authorizes only against
LOCAL cached remote-tracking refs: it does not prove current remote history,
and a remote force-rewind after the last successful fetch is not observable
here.  The wrapper emits a warning whenever it relies on that limitation.

Release candidates (#5213).  ``deployable_tag_at()`` keeps its exact semantics.  A
second, separate step in the wrapper makes ONE more case deployable: an ``-rcN`` tag
(``parse_rc_tag``) at HEAD whose tag exists on ``origin`` AND peels to HEAD's commit
there, with HEAD an ancestor of ``origin/release/X.Y.Z`` (``X.Y.Z`` from the tag's own
matched groups).  The anchor is the TAG on origin, which only the release seat can
create; the branch alone is not one (anyone with write access can create a
``release/*`` branch).  That step runs only after today's dev/main check said no, shares
the wrapper's one deadline, FAILS CLOSED on any failure, and returns the accepted
``-rcN`` tag(s) only.  Accepting a name here says nothing about a signature: the
self-reload check verifies one itself, and takes only a signed ``-rcN`` tag (#5618).
"""

from __future__ import annotations

import math
import numbers
import os
import re
import signal
import subprocess
import sys
import time
from typing import NamedTuple

# Same regex the shell script uses (`grep -E '^(v|deploy/)'`) and the same
# pattern test_health_version_gate.py's deployable_tags() reference function
# describes (refs/tags/v* UNION refs/tags/deploy/*) — but this predicate
# enumerates tags AT HEAD (`git tag --points-at`), never the whole-repo
# `for-each-ref` scan deployable_tags() uses to find the max version. That
# function is a read-only reference for the PATTERN, not a function to call
# from here — it scans every tag in the repo, which is the wrong shape for
# "what's deployable right now, at this commit."
_DEPLOYABLE_TAG_PATTERN = re.compile(r"^(v|deploy/)")
_TIMEOUT_PATTERN = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)([smhd]?)$")
_TIMEOUT_MULTIPLIERS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _invalid_timeout() -> ValueError:
    return ValueError("invalid timeout: must be a positive finite number")


def _validate_timeout(timeout: float) -> float:
    """Return a positive finite numeric timeout or fail before starting git."""
    if isinstance(timeout, bool) or not isinstance(timeout, numbers.Real):
        raise _invalid_timeout()
    seconds = float(timeout)
    if not math.isfinite(seconds) or seconds <= 0:
        raise _invalid_timeout()
    return seconds


def parse_timeout_seconds(value: str) -> float:
    """Parse shell timeout input: positive decimal seconds with s/m/h/d.

    This intentionally accepts the useful single-unit GNU ``timeout`` syntax
    but not compound durations (for example ``1h30m``).
    """
    if not isinstance(value, str):
        raise _invalid_timeout()
    match = _TIMEOUT_PATTERN.fullmatch(value)
    if match is None:
        raise _invalid_timeout()
    seconds = float(value[:-1] if match.group(1) else value) * _TIMEOUT_MULTIPLIERS[
        match.group(1)
    ]
    # A huge finite decimal can become infinity after its unit conversion.
    if not math.isfinite(seconds) or seconds <= 0:
        raise _invalid_timeout()
    return seconds


def _run_git(args: list[str], repo_path: str) -> subprocess.CompletedProcess:
    """Run a git command in repo_path; return CompletedProcess (check=False)."""
    return subprocess.run(
        ["git", *args],
        cwd=repo_path,
        capture_output=True,
        text=True,
    )


# ---------------------------------------------------------------------------
# The -rcN case (#5213): pure helpers
# ---------------------------------------------------------------------------

# Anchored, parsed groups, ASCII digits only. Never `"-rc" in tag`, never a prefix or substring
# compare of versions: `v0.5.9-rc1` must not match `release/0.5.90` or `release/0.5.9-hotfix`.
_RC_TAG_PATTERN = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)-rc([0-9]+)")
# `git ls-remote` prints `<object id>\t<ref>`: 40 hex (sha1) or 64 hex (sha256), then a TAB.
_LS_REMOTE_LINE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\t(\S+)")


def parse_rc_tag(name: str) -> "tuple[str, str, str, str] | None":
    """Return the four matched group strings of ``vX.Y.Z-rcN``, or ``None``.

    ``fullmatch`` on ``^v(\\d+)\\.(\\d+)\\.(\\d+)-rc(\\d+)$`` with ASCII digits. The release
    branch is ``release/{X}.{Y}.{Z}`` built from these strings, exactly.
    """
    if not isinstance(name, str):
        return None
    match = _RC_TAG_PATTERN.fullmatch(name)
    return match.groups() if match else None


def _release_branch(tag: str) -> "str | None":
    parsed = parse_rc_tag(tag)
    if parsed is None:
        return None
    return "release/{}.{}.{}".format(*parsed[:3])


def rc_candidate_tags_at(repo_path: str, head: str = "HEAD") -> "list[str]":
    """Tags at ``head`` that pass ``parse_rc_tag``, sorted. Shape only: local, no network,
    no ancestry. The wrapper uses it to decide whether a second step is needed at all, and
    install.sh's L1 pre-flight uses it to find the release branch to look for."""
    points_at = _run_git(["tag", "--points-at", head], repo_path)
    if points_at.returncode != 0:
        return []
    return sorted(
        line.strip()
        for line in points_at.stdout.splitlines()
        if parse_rc_tag(line.strip()) is not None
    )


def rc_local_ancestry_ok(repo_path: str, tag: str, head: str = "HEAD") -> bool:
    """True when the local ``origin/release/X.Y.Z`` for ``tag`` exists and ``head`` is an
    ancestor of it (``merge-base --is-ancestor``). An absent ref, a non-rc name or an
    unreadable repo is ``False``, never an exception. Reads local refs only."""
    branch = _release_branch(tag)
    if branch is None:
        return False
    ref = f"refs/remotes/origin/{branch}"
    try:
        exists = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo_path)
        if exists.returncode != 0:
            return False
        return _run_git(["merge-base", "--is-ancestor", head, ref], repo_path).returncode == 0
    except OSError:
        return False


def rc_local_branch_present(repo_path: str, tag: str) -> bool:
    """True when the local ``origin/release/X.Y.Z`` for ``tag`` exists at all. install.sh's L1
    uses it to tell "this clone has not seen the branch" from "the branch does not hold HEAD"."""
    branch = _release_branch(tag)
    if branch is None:
        return False
    try:
        return (
            _run_git(
                ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"],
                repo_path,
            ).returncode
            == 0
        )
    except OSError:
        return False


_REF_PRINT_LIMIT = 120


def _printable_ref(name: str) -> str:
    """A ref name for a log line. Names listed by the remote are untrusted: every character
    outside printable ASCII (0x21-0x7e) is written as a ``\\xNN`` / ``\\uNNNN`` escape, and the
    result is cut to ``_REF_PRINT_LIMIT`` characters plus ``...`` when it was longer."""
    out = []
    for ch in name:
        code = ord(ch)
        if 0x21 <= code <= 0x7E:
            out.append(ch)
        elif code <= 0xFF:
            out.append(f"\\x{code:02x}")
        else:
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
    text = "".join(out)
    return text if len(text) <= _REF_PRINT_LIMIT else text[:_REF_PRINT_LIMIT] + "..."


def _read_ls_remote(text: str, tag: str) -> "tuple[str | None, str | None]":
    """Parse ``git ls-remote origin refs/tags/<tag> refs/tags/<tag>^{}`` strictly.

    Returns ``(commit, None)`` on accept or ``(None, reason)`` on refusal; exactly one is
    ``None``. The commit is the ``^{}`` line's id when present (annotated), else the plain
    line's id (lightweight; git prints no ``^{}`` line for it). Refusal: empty output, a line
    that is not ``<id>\\t<ref>``, a ref name other than the two asked for, a repeated ref, or a
    peeled line with no plain line. The reason never carries a malformed line's content, and
    prints every ref name through ``_printable_ref``.
    """
    plain = f"refs/tags/{tag}"
    peeled = f"{plain}^{{}}"
    found: "dict[str, str]" = {}
    number = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        number += 1
        match = _LS_REMOTE_LINE.fullmatch(line)
        if match is None:
            return None, f"origin's listing line {number} is not \"<id><TAB><ref>\""
        oid, ref = match.groups()
        if ref not in (plain, peeled):
            return None, f"origin listed a ref that was not asked for: {_printable_ref(ref)}"
        if ref in found:
            return None, f"origin listed {_printable_ref(ref)} twice"
        found[ref] = oid
    if not found:
        return None, "tag not found on origin"
    if plain not in found:
        return None, f"origin listed {_printable_ref(peeled)} without {_printable_ref(plain)}"
    return found.get(peeled, found[plain]), None


def peeled_commit_from_ls_remote(text: str, tag: str) -> "str | None":
    """The commit a remote tag peels to (see ``_read_ls_remote``), or ``None`` for any refusal.
    ``None`` is a REFUSAL at the caller: it is not an absence of evidence about the tag."""
    return _read_ls_remote(text, tag)[0]


class _BoundedResult(NamedTuple):
    started: bool
    timed_out: bool
    returncode: "int | None"
    stdout: str
    stderr: str


def _run_git_bounded(
    args: "list[str]", repo_path: str, timeout_seconds: float, label: str = "fetch"
) -> _BoundedResult:
    """Run ``git <args>`` in a private POSIX process group, bounded by ``timeout_seconds``.

    The one bounded runner: the wrapper's first fetch and the -rcN step's fetch and
    ls-remote all use it.  The command gets a newly-created session/process group; on expiry
    the group is SIGKILLed and the direct ``git`` child reaped without waiting on pipes a
    descendant held.  A cleanup that cannot finish raises ``RuntimeError`` after the capture
    pipes are closed, never a quiet verdict.  A launch failure is ``started=False``.
    """
    try:
        process = subprocess.Popen(
            ["git", *args],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return _BoundedResult(False, False, None, "", "")

    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        # This process group was created by this call (start_new_session),
        # never discovered by process name or inherited from the caller.
        # One finally around the ENTIRE killpg+wait sequence: the capture
        # pipes must close on every exit from this block, including a
        # genuine killpg OSError and a wait() that itself times out -- not
        # only the wait() branch (#3133 review suggestion #1).
        try:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise RuntimeError(
                    f"timed-out deploy-tag {label} cleanup failed to terminate owned process group"
                ) from exc
            try:
                # Reap direct git without another communicate(): a surviving
                # escaped descendant could retain a capture pipe indefinitely.
                process.wait(timeout=1)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"timed-out deploy-tag {label} could not reap git") from exc
        finally:
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
        return _BoundedResult(True, True, None, "", "")
    return _BoundedResult(True, False, process.returncode, stdout or "", stderr or "")


def deployable_tag_at(repo_path: str, head: str = "HEAD") -> "str | None":
    """Return the deployable tag(s) at ``head``, or ``None`` if not deployable.

    A commit is "deployable" when BOTH hold:
      1. One or more tags matching ``^(v|deploy/)`` point at ``head``
         (``git tag --points-at <head>``, filtered — never
         ``for-each-ref``/``deployable_tags()``, which scans the whole
         repo for the max version rather than what's at THIS commit).
      2. ``head`` is an ancestor of ``origin/dev`` OR ``origin/main``
         (``git merge-base --is-ancestor``, which dereferences an
         annotated tag to its commit automatically — no separate
         tag-vs-commit handling needed; the ancestry check always uses
         ``head`` itself, never a bare tag name, so it stays unambiguous
         when several tags point at the same commit).

    A tag matching the pattern but on a commit that is NOT an ancestor of
    either ref is an UNMERGED local tag — the guard's whole point is that a
    same-named tag must not bypass it on unmerged work, so this returns
    ``None`` in that case, not the tag.

    If ``origin/dev``/``origin/main`` don't exist locally at all (e.g. a
    repo with no such remote-tracking refs configured), ``git merge-base
    --is-ancestor`` simply fails to resolve them and returns non-zero —
    treated here as "not an ancestor" (``None``), the correct fail-closed
    behavior for an absent/stale ref, never a raised exception.

    Multiple matching tags are joined by ``,`` in SORTED order — mirrors
    the shell script's ``ALPHA_TAG`` (its own ``paste -sd, -`` of
    ``git tag --points-at``'s output), but deterministic rather than
    git's arbitrary tag-iteration order. A small, deliberate improvement
    over the shell's own unsorted behavior.

    Performs NO fetching — callers use
    ``refresh_and_check_deployable_tag_at`` when they need a bounded refresh.
    """
    points_at = _run_git(["tag", "--points-at", head], repo_path)
    if points_at.returncode != 0:
        return None

    candidates = sorted(
        line.strip()
        for line in points_at.stdout.splitlines()
        if line.strip() and _DEPLOYABLE_TAG_PATTERN.match(line.strip())
    )
    if not candidates:
        return None

    is_ancestor = False
    for ref in ("origin/dev", "origin/main"):
        check = _run_git(["merge-base", "--is-ancestor", head, ref], repo_path)
        if check.returncode == 0:
            is_ancestor = True
            break

    if not is_ancestor:
        return None

    return ",".join(candidates)


def refresh_and_check_deployable_tag_at(
    repo_path: str, head: str = "HEAD", timeout: float = 15.0
) -> "str | None":
    """Fetch ``origin dev main`` in a private POSIX group, then call
    ``deployable_tag_at()`` against whatever local refs now exist.

    Used by the engine call sites (flows.py's ``_apply_marketplace_rebuilt``,
    cli.py's ``build_command``) and the installer shell wrapper.

    A non-zero fetch, timeout, missing ``origin``, or launch failure emits one
    bounded stderr warning and falls through to the predicate.  That verdict
    rests on LOCAL cached refs, whose current remote freshness is unverified;
    it is not a claim that remote history is current or cannot have rewound.
    A stale or absent ref may therefore reject a deployable tag, while a cached
    ref can still contain a commit later removed from the remote.

    Timeout cleanup is supported on Linux/macOS POSIX only.  The fetch gets a
    newly-created session/process group; on expiry the wrapper SIGKILLs that
    owned group and reaps its direct ``git`` child without waiting on pipes a
    descendant held.  This intentionally does not claim to reap descendants
    that escaped that newly-created group.

    Release candidates (#5213): when that verdict is ``None`` and an ``-rcN`` tag
    is at ``head``, a SECOND step (``_accepted_rc_tags``) decides, inside what is
    left of the same deadline: a separate fetch of ``release/X.Y.Z`` only, a
    ``git ls-remote`` proving origin's tag peels to ``head``'s commit, then the
    local ancestry check.  Unlike the first fetch it FAILS CLOSED: any failure,
    timeout or missing ref refuses that candidate and prints one stderr line saying
    which part refused.  A commit the first verdict accepts runs none of this.
    """
    timeout_seconds = _validate_timeout(timeout)
    if os.name != "posix":
        raise RuntimeError("deploy-tag refresh timeout cleanup requires POSIX process groups")
    # ONE deadline from wrapper start: the first fetch and every -rcN git call share it.
    deadline = time.monotonic() + timeout_seconds

    fetched = _run_git_bounded(["fetch", "--quiet", "origin", "dev", "main"], repo_path, timeout_seconds)
    if not fetched.started:
        print(
            "deploy-tag: WARNING — refresh could not start; verdict uses LOCAL "
            "cached refs and current remote freshness is unverified.",
            file=sys.stderr,
        )
    elif fetched.timed_out:
        print(
            "deploy-tag: WARNING — refresh timed out; verdict uses LOCAL "
            "cached refs and current remote freshness is unverified.",
            file=sys.stderr,
        )
    elif fetched.returncode != 0:
        print(
            "deploy-tag: WARNING — refresh failed; verdict uses LOCAL "
            "cached refs and current remote freshness is unverified.",
            file=sys.stderr,
        )

    # Today's rule, exactly. A commit that passes it runs NO new code (#5213).
    verdict = deployable_tag_at(repo_path, head)
    if verdict:
        return verdict
    return _accepted_rc_tags(repo_path, head, deadline)


def _accepted_rc_tags(repo_path: str, head: str, deadline: float) -> "str | None":
    """The -rcN second step (#5213): the accepted ``-rcN`` tags at ``head`` joined by ``,``
    (sorted), or ``None``.  FAIL CLOSED: unlike the first fetch, a failed, timed-out or
    unreadable step here refuses; cached refs never stand in for it.  One bounded stderr
    line per refused candidate names the part that refused."""
    if not os.path.isdir(repo_path):  # no repository, so no candidate: today's refusal stands
        return None
    try:
        candidates = rc_candidate_tags_at(repo_path, head)
    except Exception:  # noqa: BLE001 - no candidate can be established: today's refusal stands
        return None
    accepted = []
    for tag in candidates:
        refusal = _rc_candidate_refusal(repo_path, tag, head, deadline)
        if refusal is None:
            accepted.append(tag)
        else:
            print(f"deploy-tag: rc candidate {tag} refused: {refusal}.", file=sys.stderr)
    return ",".join(accepted) or None


def _rc_candidate_refusal(repo_path: str, tag: str, head: str, deadline: float) -> "str | None":
    """Why ``tag`` is not accepted, or ``None`` when it is. All three parts must succeed:
    (a) a separate fetch of exactly the one release branch, (b) origin's tag peels to
    ``head``'s commit, (c) ``head`` is an ancestor of that branch."""
    branch = _release_branch(tag)
    if branch is None:  # unreachable for a candidate; refuse rather than assume
        return "tag is not an rc tag"

    # a. The branch gets its OWN fetch, never added to the dev/main one: one missing ref makes
    #    git refuse the whole command (rc 128) and leaves dev/main stale.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return f"time limit used up before the {branch} fetch"
    refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
    fetched = _run_git_bounded(["fetch", "--quiet", "origin", refspec], repo_path, remaining)
    if not fetched.started:
        return f"{branch} branch fetch could not start"
    if fetched.timed_out:
        return f"{branch} branch fetch timed out"
    if fetched.returncode != 0:
        return f"{branch} branch fetch failed (origin has no such branch, or is unreachable)"

    # b. The tag must be ON origin and peel to HEAD's commit. Commits are compared, never
    #    tag-object ids: an annotated and a lightweight tag on one commit are one candidate.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "time limit used up before the remote tag check"
    listed = _run_git_bounded(
        ["ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
        repo_path,
        remaining,
        label="ls-remote",
    )
    if not listed.started:
        return "remote tag check could not start"
    if listed.timed_out:
        return "remote tag check timed out"
    if listed.returncode != 0:
        return "remote tag check failed"
    remote_commit, why = _read_ls_remote(listed.stdout, tag)
    if remote_commit is None:
        return why or "tag not found on origin"
    try:
        local = _run_git(["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], repo_path)
    except OSError:
        return "HEAD could not be resolved"
    if local.returncode != 0 or local.stdout.strip().lower() != remote_commit.lower():
        return "origin's tag is not at this commit"

    # c. HEAD must be on the release branch of that exact version (local ref, just refreshed).
    if not rc_local_ancestry_ok(repo_path, tag, head):
        return f"HEAD is not an ancestor of origin/{branch}"
    return None
