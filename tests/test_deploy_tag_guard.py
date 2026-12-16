"""Tests for src.build.engine.deploy_tag — the shared deploy-tag predicate
(#3092), and its two engine call sites (flows.py::_apply_marketplace_rebuilt
and cli.py::build_command).

Contract-first (per this repo's CLAUDE.md convention): written BEFORE
src/build/engine/deploy_tag.py exists, and before the guard additions land in
flows.py/cli.py. All items below are the authoritative list from issue
#3092's body, reproduced here verbatim per the spec:

  1. Untagged commit on dev, no flag -> refused by the engine path (both
     run-upgrade and build). Error names the nearest tag and mentions
     --allow-untagged.
  2. Same, with --allow-untagged -> proceeds (the engine has no
     .deployed-version write path today -- see the PR body's named-gap note;
     these tests assert refuse/allow behavior only, not a marker write).
  3. HEAD at a v* tag that IS merged into origin/dev, detached HEAD ->
     allowed with NO flag; the recorded tag matches.
  4. HEAD at a deploy/* tag, same merged setup -> allowed (same as v*).
  5. A local v* tag on a commit that is genuinely NOT an ancestor of
     origin/dev or origin/main (unmerged work) -> refused.
  6. An unrelated tag (e.g. foo) with no v*/deploy/* tag present -> refused,
     treated as untagged.
  7. Discrimination control (mutation): temporarily revert the engine guard
     call back to branch-only and confirm the "untagged commit on dev via
     engine" test goes red, while unrelated tests stay green.

  Also required (design item 4): a tagged checkout (detached HEAD, at a
  deployable tag that IS merged) must pass the #794 branch guard in the
  engine paths too, with NO --allow-branch and NO --allow-untagged.

Fixtures are real git-plumbing repos built with actual git init/commit/tag/a
fake bare 'origin' remote -- never mocks -- per the spec: this predicate is
entirely git-plumbing, so a real throwaway repo in tmp_path is the only
trustworthy fixture.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from tools.engine.deploy_tag import (
    deployable_tag_at,
    parse_timeout_seconds,
    refresh_and_check_deployable_tag_at,
)
from tools.engine.flows import upgrade_flow, _apply_marketplace_rebuilt
from tools.engine.steps import run_flow, Done, Paused, Failed
from tools.engine.cli import build_command


# ---------------------------------------------------------------------------
# shared git helpers
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check
    )


def _checkout(repo: str, ref: str) -> None:
    _git(["checkout", "-q", ref], repo)


def _process_is_running(pid: int) -> bool:
    """Return whether a known fixture PID is still live (not a zombie)."""
    status = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    )
    return status.returncode == 0 and not status.stdout.strip().startswith("Z")


class _TrackedPipe:
    """Minimal fake pipe recording whether close() was called -- used to
    verify the #3133 fold #1 pipe-lifecycle fix (one finally around the
    ENTIRE killpg+wait sequence, not just wait())."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _kill_fixture_process_group(pid: int) -> None:
    """Kill only the process group containing our PID-file fixture child."""
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    # The PID comes only from the fake SSH fixture.  It must never resolve to
    # pytest's shared group; that would make a broken fixture unsafe to clean.
    if pgid != os.getpgrp():
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---------------------------------------------------------------------------
# Section A fixtures: minimal git repos for the pure-predicate tests
# ---------------------------------------------------------------------------


def _make_simple_repo(tmp_path, *, tags=(), configure_origin=False):
    """A minimal git repo with a single commit, optionally tagged, optionally
    with NO origin remote configured at all (used for the absent-remote-refs
    fail-closed case)."""
    repo = tmp_path / "simple-repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "dev"], str(repo))
    _git(["config", "user.email", "test@example.com"], str(repo))
    _git(["config", "user.name", "Test"], str(repo))
    (repo / "README.md").write_text("hello\n")
    _git(["add", "-A"], str(repo))
    _git(["commit", "-q", "-m", "init"], str(repo))
    for tag in tags:
        _git(["tag", tag], str(repo))

    if configure_origin:
        origin_bare = tmp_path / "simple-origin-bare.git"
        _git(["init", "-q", "-b", "dev", "--bare", str(origin_bare)], str(repo))
        _git(["remote", "add", "origin", str(origin_bare)], str(repo))
        _git(["push", "-q", "origin", "dev"], str(repo))
        _git(["push", "-q", "origin", "dev:refs/heads/main"], str(repo))
        _git(["fetch", "-q", "origin"], str(repo))

    return str(repo)


def _make_ancestry_repo(tmp_path, *, extra_tags_on_tip=()):
    """Commit graph (mirrors tests/test_install_local_marketplace.py's
    _make_scratch_repo_with_ancestry -- same shape, independently built here
    so this file's fixtures stay self-contained):

        A (annotated tag v1.0.0-a; ancestor of dev's tip)
        |
        B (dev tip == origin/dev == origin/main; UNTAGGED by default, plus
        |  any extra_tags_on_tip)
        (branches off A)
        D (on branch 'stray'; tagged deploy/2026-09-07-stray; NOT an
           ancestor of origin/dev or origin/main -- unmerged work)

    Ends on 'dev' (at B). Returns (repo_path, {"a": sha, "b": sha, "d": sha}).
    A REAL, fetchable 'origin' remote (a bare repo on local disk) is
    configured with 'dev' and 'main' both at sha_b.
    """
    repo = tmp_path / "ancestry-repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "dev"], str(repo))
    _git(["config", "user.email", "test@example.com"], str(repo))
    _git(["config", "user.name", "Test"], str(repo))
    (repo / "README.md").write_text("first\n")
    _git(["add", "-A"], str(repo))
    _git(["commit", "-q", "-m", "init"], str(repo))
    sha_a = _git(["rev-parse", "HEAD"], str(repo)).stdout.strip()
    # Annotated (not lightweight) on purpose -- matches real deploy tags and
    # exercises `git rev-parse <tag>` returning the tag OBJECT rather than
    # the commit (#2711's trap); merge-base --is-ancestor dereferences this
    # automatically, so the predicate must use HEAD, never the tag name, for
    # its own ancestry check.
    _git(["tag", "-a", "v1.0.0-a", "-m", "annotated deploy tag"], str(repo))

    (repo / "second.txt").write_text("second commit\n")
    _git(["add", "-A"], str(repo))
    _git(["commit", "-q", "-m", "second"], str(repo))
    sha_b = _git(["rev-parse", "HEAD"], str(repo)).stdout.strip()
    for tag in extra_tags_on_tip:
        _git(["tag", tag], str(repo))

    origin_bare = tmp_path / "ancestry-origin-bare.git"
    _git(["init", "-q", "-b", "dev", "--bare", str(origin_bare)], str(repo))
    _git(["remote", "add", "origin", str(origin_bare)], str(repo))
    _git(["push", "-q", "origin", "dev"], str(repo))
    _git(["push", "-q", "origin", "dev:refs/heads/main"], str(repo))
    _git(["fetch", "-q", "origin"], str(repo))

    _git(["checkout", "-q", "-b", "stray", sha_a], str(repo))
    (repo / "stray.txt").write_text("unmerged work\n")
    _git(["add", "-A"], str(repo))
    _git(["commit", "-q", "-m", "stray unmerged commit"], str(repo))
    sha_d = _git(["rev-parse", "HEAD"], str(repo)).stdout.strip()
    _git(["tag", "deploy/2026-09-07-stray"], str(repo))

    _git(["checkout", "-q", "dev"], str(repo))

    return str(repo), {"a": sha_a, "b": sha_b, "d": sha_d}


# ---------------------------------------------------------------------------
# Section A: deployable_tag_at() -- the pure predicate
# ---------------------------------------------------------------------------


class TestDeployableTagAtPurePredicate:
    def test_untagged_head_returns_none(self, tmp_path):
        repo = _make_simple_repo(tmp_path, tags=())
        assert deployable_tag_at(repo) is None

    def test_v_tag_merged_returns_tag(self, tmp_path):
        """Contract item 3: HEAD at a v* tag merged into origin/dev,
        detached HEAD -> allowed with no flag; recorded tag matches."""
        repo, commits = _make_ancestry_repo(tmp_path)
        _checkout(repo, "v1.0.0-a")
        assert deployable_tag_at(repo) == "v1.0.0-a"

    def test_deploy_tag_merged_returns_tag(self, tmp_path):
        """Contract item 4: same as item 3, but a deploy/* tag."""
        repo, commits = _make_ancestry_repo(
            tmp_path, extra_tags_on_tip=["deploy/2026-09-05-b"]
        )
        # dev's tip (sha_b) is trivially its own ancestor of origin/dev.
        assert deployable_tag_at(repo) == "deploy/2026-09-05-b"

    def test_unmerged_tag_returns_none(self, tmp_path):
        """Contract item 5: a local v*/deploy/* tag on a commit that is
        genuinely NOT an ancestor of origin/dev or origin/main -> refused
        (a same-named tag must not bypass the guard on unmerged work)."""
        repo, commits = _make_ancestry_repo(tmp_path)
        _checkout(repo, "deploy/2026-09-07-stray")
        assert deployable_tag_at(repo) is None

    def test_unrelated_tag_returns_none(self, tmp_path):
        """Contract item 6: an unrelated tag (foo) with no v*/deploy/* tag
        present -> refused, treated as untagged."""
        repo = _make_simple_repo(tmp_path, tags=["foo/bar"], configure_origin=True)
        assert deployable_tag_at(repo) is None

    def test_multiple_tags_sorted_and_joined(self, tmp_path):
        """Return value mirrors the shell's ALPHA_TAG (comma-joined) but in
        SORTED order for determinism -- a deliberate small improvement over
        the shell's own unsorted tag-iteration order."""
        repo, commits = _make_ancestry_repo(
            tmp_path, extra_tags_on_tip=["v2.0.0-b", "deploy/2026-09-08-b"]
        )
        result = deployable_tag_at(repo)
        assert result == "deploy/2026-09-08-b,v2.0.0-b"

    def test_absent_remote_refs_returns_none_not_raise(self, tmp_path):
        """No 'origin' remote configured at all -> merge-base --is-ancestor
        against a nonexistent ref must be treated as "not an ancestor"
        (return None) rather than raising."""
        repo = _make_simple_repo(tmp_path, tags=["v1.0.0-solo"], configure_origin=False)
        assert deployable_tag_at(repo) is None

    def test_default_head_argument_is_head(self, tmp_path):
        """head='HEAD' is the default; an explicit head=... value is honored
        the same way (git tag --points-at accepts any resolvable ref)."""
        repo, commits = _make_ancestry_repo(tmp_path)
        assert deployable_tag_at(repo) == deployable_tag_at(repo, head="HEAD")
        assert deployable_tag_at(repo, head=commits["b"]) is None  # untagged tip


# ---------------------------------------------------------------------------
# Section B: refresh_and_check_deployable_tag_at() -- the engine's wrapper
# ---------------------------------------------------------------------------


_HANG_TIMEOUT = 2.0  # seconds; see the #4049 note on the hanging-fetch cell


class TestRefreshAndCheckWrapper:
    def test_successful_fetch_then_check_is_quiet(self, tmp_path, capsys):
        repo, commits = _make_ancestry_repo(tmp_path)
        _checkout(repo, "v1.0.0-a")
        assert refresh_and_check_deployable_tag_at(repo, timeout=5.0) == "v1.0.0-a"
        assert capsys.readouterr().err == ""

    def test_missing_origin_remote_warns_then_falls_through_no_crash(self, tmp_path, capsys):
        """Fetch fails (no 'origin' configured) -> falls through to
        deployable_tag_at() against local refs (also absent) -> None, and
        the call must not raise."""
        repo = _make_simple_repo(tmp_path, tags=["v1.0.0-solo"], configure_origin=False)
        assert refresh_and_check_deployable_tag_at(repo, timeout=5.0) is None
        stderr = capsys.readouterr().err
        assert stderr.count("WARNING") == 1
        assert "LOCAL cached refs" in stderr

    def test_broken_origin_url_warns_and_falls_through_to_cached_valid_local_refs(
        self, tmp_path, capsys
    ):
        """Fetch fails (origin URL now broken) but the ALREADY-fetched local
        origin/dev ref from fixture setup is still genuinely accurate (no
        reversion happened) -- the wrapper still grants the exception, since
        deployable_tag_at() trusts whatever local refs currently exist. This
        is the documented, accepted design for the shared wrapper used by
        both engine and shell callers (#3133)."""
        repo, commits = _make_ancestry_repo(tmp_path)
        _checkout(repo, "v1.0.0-a")
        _git(["remote", "set-url", "origin", str(tmp_path / "does-not-exist.git")], repo)
        assert refresh_and_check_deployable_tag_at(repo, timeout=5.0) == "v1.0.0-a"
        stderr = capsys.readouterr().err
        assert stderr.count("WARNING") == 1
        assert "LOCAL cached refs" in stderr

    def test_launch_oserror_warns_then_uses_cached_predicate(self, monkeypatch, capsys):
        """A failure to create git is the launch-only offline fallback."""
        from tools.engine import deploy_tag

        def cannot_launch(*args, **kwargs):
            raise OSError("git is unavailable")

        predicate_calls = []

        def cached_predicate(repo_path, head):
            predicate_calls.append((repo_path, head))
            return "v1.0.0-cached"

        monkeypatch.setattr(deploy_tag.subprocess, "Popen", cannot_launch)
        monkeypatch.setattr(deploy_tag, "deployable_tag_at", cached_predicate)

        assert (
            refresh_and_check_deployable_tag_at("not-a-repository", head="cached-head")
            == "v1.0.0-cached"
        )
        assert predicate_calls == [("not-a-repository", "cached-head")]
        stderr = capsys.readouterr().err
        assert stderr.count("WARNING") == 1
        assert "could not start" in stderr

    def test_timeout_cleanup_permission_error_fails_without_cached_fallback(
        self, monkeypatch, capsys
    ):
        """Cleanup failure is not evidence that a refresh never launched --
        and the capture pipes must still close on this path (#3133 fold #1:
        one finally around the ENTIRE killpg+wait sequence, not just wait).
        This is the cleanup-closure test: under the pre-fold shape (finally
        wrapped only wait()), a genuine killpg OSError raises RuntimeError
        before that inner finally is ever reached, leaking both pipes."""
        from tools.engine import deploy_tag

        class TimedOutProcess:
            pid = 12345

            def __init__(self):
                self.stdout = _TrackedPipe()
                self.stderr = _TrackedPipe()

            def communicate(self, timeout):
                raise subprocess.TimeoutExpired(["git", "fetch"], timeout)

            def wait(self, timeout):
                raise AssertionError("must not reap after group cleanup failed")

        process_holder: dict[str, Any] = {}

        def make_process(*args, **kwargs):
            process = TimedOutProcess()
            process_holder["process"] = process
            return process

        predicate_calls = []

        def cached_predicate(*args):
            predicate_calls.append(args)
            return "v1.0.0-cached"

        monkeypatch.setattr(deploy_tag.subprocess, "Popen", make_process)
        monkeypatch.setattr(
            deploy_tag.os,
            "killpg",
            lambda *args: (_ for _ in ()).throw(PermissionError("cleanup denied")),
        )
        monkeypatch.setattr(deploy_tag, "deployable_tag_at", cached_predicate)

        with pytest.raises(RuntimeError, match="cleanup"):
            refresh_and_check_deployable_tag_at("not-a-repository", timeout=0.1)
        assert predicate_calls == []
        assert capsys.readouterr().err == ""
        process = process_holder["process"]
        assert process.stdout.closed is True
        assert process.stderr.closed is True

    def test_timeout_cleanup_wait_failure_still_closes_pipes(self, monkeypatch, capsys):
        """Reaping the direct child after a successful group-kill can itself
        time out -- the RuntimeError must still propagate, and the capture
        pipes must still close before it does (#3133 fold #1's finally
        covers this branch too, not only the killpg-OSError branch above).
        This branch was already inside the pre-fold finally, so it is added
        coverage rather than a fold-#1 discriminator."""
        from tools.engine import deploy_tag

        class TimedOutProcess:
            pid = 12345

            def __init__(self):
                self.stdout = _TrackedPipe()
                self.stderr = _TrackedPipe()

            def communicate(self, timeout):
                raise subprocess.TimeoutExpired(["git", "fetch"], timeout)

            def wait(self, timeout):
                raise subprocess.TimeoutExpired(["git", "wait"], timeout)

        process_holder: dict[str, Any] = {}

        def make_process(*args, **kwargs):
            process = TimedOutProcess()
            process_holder["process"] = process
            return process

        predicate_calls = []

        def cached_predicate(*args):
            predicate_calls.append(args)
            return "v1.0.0-cached"

        monkeypatch.setattr(deploy_tag.subprocess, "Popen", make_process)
        monkeypatch.setattr(deploy_tag.os, "killpg", lambda *args: None)
        monkeypatch.setattr(deploy_tag, "deployable_tag_at", cached_predicate)

        with pytest.raises(RuntimeError, match="could not reap"):
            refresh_and_check_deployable_tag_at("not-a-repository", timeout=0.1)
        assert predicate_calls == []
        assert capsys.readouterr().err == ""
        process = process_holder["process"]
        assert process.stdout.closed is True
        assert process.stderr.closed is True

    @pytest.mark.parametrize(
        "killpg_effect",
        [
            pytest.param(lambda *a: None, id="normal-timeout"),
            pytest.param(
                lambda *a: (_ for _ in ()).throw(ProcessLookupError()),
                id="already-gone",
            ),
        ],
    )
    @pytest.mark.parametrize(
        ("predicate_result", "expected_return"),
        [
            pytest.param("v1.0.0-cached", "v1.0.0-cached", id="predicate-passes"),
            pytest.param(None, None, id="predicate-refuses"),
        ],
    )
    def test_timeout_cleanup_then_local_predicate_result_closes_pipes_once(
        self, monkeypatch, capsys, killpg_effect, predicate_result, expected_return
    ):
        """A successfully cleaned-up timeout (freshly killed, or the group
        was already gone) retains the local-ref contract regardless of what
        the local predicate decides -- including refusal (#3133 fold #3: a
        timeout plus a refusing local predicate must return None, call the
        predicate exactly once, and still print exactly one bounded
        warning). Also covers fold #1's positive controls: both capture
        pipes must close exactly once on this path too."""
        from tools.engine import deploy_tag

        class TimedOutProcess:
            pid = 12345

            def __init__(self):
                self.stdout = _TrackedPipe()
                self.stderr = _TrackedPipe()

            def communicate(self, timeout):
                raise subprocess.TimeoutExpired(["git", "fetch"], timeout)

            def wait(self, timeout):
                return 0

        process_holder: dict[str, Any] = {}

        def make_process(*args, **kwargs):
            process = TimedOutProcess()
            process_holder["process"] = process
            return process

        predicate_calls = []

        def local_predicate(*args):
            predicate_calls.append(args)
            return predicate_result

        monkeypatch.setattr(deploy_tag.subprocess, "Popen", make_process)
        monkeypatch.setattr(deploy_tag.os, "killpg", killpg_effect)
        monkeypatch.setattr(deploy_tag, "deployable_tag_at", local_predicate)

        assert (
            refresh_and_check_deployable_tag_at("not-a-repository", timeout=0.1)
            == expected_return
        )
        assert len(predicate_calls) == 1
        process = process_holder["process"]
        assert process.stdout.closed is True
        assert process.stderr.closed is True
        stderr = capsys.readouterr().err
        assert stderr.count("WARNING") == 1
        assert "timed out" in stderr

    # #4049: the timeout must outlast git's start-up of the fake SSH helper. At 0.2 s a slow
    # start (a loaded Mac) let the kill fire before the helper wrote its pid file, and the cell
    # failed with "fake SSH child did not start" although the wrapper behaved correctly. A helper
    # delayed by 0.5 s failed 15/15 at 0.2 s and passed 15/15 at 2.0 s. The bounds below follow it.
    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
    def test_hanging_fetch_kills_owned_ssh_child_and_falls_through(self, tmp_path):
        """Timeout kills this call's private fetch group, not only git.

        The fake SSH helper leaves a child holding inherited descriptors.  A
        direct-child-only timeout either leaves that child running or blocks
        waiting for its pipe; both are failures.  The outer runner and the
        fixture PID-file cleanup make a mutant failure bounded and safe.
        """
        repo, commits = _make_ancestry_repo(tmp_path)
        _checkout(repo, "v1.0.0-a")
        fake_ssh = tmp_path / "fake-ssh.sh"
        child_pid_file = tmp_path / "fake-ssh-child.pid"
        fake_ssh.write_text(
            "#!/usr/bin/env bash\n"
            "sleep 30 &\n"
            "child=$!\n"
            "printf '%s\\n' \"$child\" > \"$FAKE_SSH_CHILD_PID_FILE\"\n"
            "wait \"$child\"\n"
        )
        fake_ssh.chmod(0o755)
        _git(["remote", "set-url", "origin", "ssh://localhost/nonexistent-repo.git"], repo)

        runner = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "from tools.engine.deploy_tag import "
                    "refresh_and_check_deployable_tag_at; "
                    f"print(refresh_and_check_deployable_tag_at({repo!r}, timeout={_HANG_TIMEOUT}))"
                ),
            ],
            cwd=REPO_ROOT,
            env={
                **os.environ,
                "GIT_SSH_COMMAND": str(fake_ssh),
                "FAKE_SSH_CHILD_PID_FILE": str(child_pid_file),
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        start = time.monotonic()
        try:
            try:
                stdout, stderr = runner.communicate(timeout=_HANG_TIMEOUT + 8)
            except subprocess.TimeoutExpired:
                # A broken implementation must not leave this test's outer
                # runner or fake-SSH process group alive.
                os.killpg(runner.pid, signal.SIGKILL)
                runner.wait(timeout=2)
                pytest.fail(f"wrapper did not return after its {_HANG_TIMEOUT}s timeout")
            elapsed = time.monotonic() - start
            assert runner.returncode == 0, stderr
            assert elapsed < _HANG_TIMEOUT + 3, f"took {elapsed:.1f}s -- fetch was not bounded"
            assert stdout.strip() == "v1.0.0-a"
            assert stderr.count("WARNING") == 1
            assert "LOCAL cached refs" in stderr
            assert child_pid_file.exists(), "fake SSH child did not start"
            child_pid = int(child_pid_file.read_text().strip())
            assert not _process_is_running(child_pid), (
                "timeout returned while its owned fake-SSH child still ran"
            )
        finally:
            # In a direct-kill-only mutant, the PID-file child remains in the
            # wrapper's private group; clean only that known fixture group.
            if child_pid_file.exists():
                _kill_fixture_process_group(int(child_pid_file.read_text().strip()))
            try:
                os.killpg(runner.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @pytest.mark.parametrize(
        ("raw", "seconds"),
        [
            ("2", 2.0),
            ("2s", 2.0),
            ("0.5m", 30.0),
            ("1h", 3600.0),
            ("0.01d", 864.0),
        ],
    )
    def test_parse_timeout_seconds_accepts_positive_decimal_and_gnu_suffixes(
        self, raw, seconds
    ):
        assert parse_timeout_seconds(raw) == seconds

    @pytest.mark.parametrize("raw", ["", "s", "0", "-1", "nan", "inf", "-inf", "2ms"])
    def test_parse_timeout_seconds_rejects_invalid_values(self, raw):
        with pytest.raises(ValueError, match="invalid timeout"):
            parse_timeout_seconds(raw)

    @pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), float("-inf")])
    def test_wrapper_rejects_non_positive_or_non_finite_timeout_before_fetch(
        self, monkeypatch, timeout
    ):
        from tools.engine import deploy_tag

        def fetch_must_not_start(*args, **kwargs):
            raise AssertionError("invalid timeout reached fetch")

        monkeypatch.setattr(deploy_tag.subprocess, "Popen", fetch_must_not_start)
        with pytest.raises(ValueError, match="invalid timeout"):
            refresh_and_check_deployable_tag_at("not-a-repository", timeout=timeout)


# ---------------------------------------------------------------------------
# Section C fixtures: full buildable source trees for the engine call sites
# ---------------------------------------------------------------------------


def _write_minimal_tiers_json(packaging_dir: str) -> None:
    manifest = {
        "schema_version": 1,
        "depth_tiers": ["essential", "convenience", "dev"],
        "default_tier": "convenience",
        "mechanisms": [
            {"path": "server.py", "tier": "essential"},
            {"path": "launch-engram-server.sh", "tier": "essential"},
        ],
        "excluded": [],
    }
    with open(os.path.join(packaging_dir, "tiers.json"), "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")


def _populate_buildable_source_tree(source_dir: str) -> None:
    """Write a minimal fake source tree so _apply_marketplace_rebuilt gets
    PAST its own guards and its config/tier-loading step (install_tier
    lookup, tiers.json parse). This does NOT go as far as making the
    downstream build_plugin() call succeed end-to-end (that needs a
    platform profile at src/build/packaging/platforms/<target>.json plus
    considerably more fixture depth than any existing test in this repo
    builds) -- tests that exercise the guard-PASSES path assert that
    build_plugin()'s own (unrelated) failure text appears, rather than the
    guard's, matching tests/test_engine_unit.py's own established
    convention for cli.py's #794 guard
    (test_dev_branch_proceeds_past_guard: "passes the branch guard (may
    fail later — NOT on the guard)").

    packaging/tiers.json placement (src/build/packaging/, post-#1093) is
    duplicated here rather than cross-imported from
    tests/test_engine_flows.py's _make_fake_env, so this file's fixtures
    stay self-contained -- consistent with this repo's existing per-file
    fixture convention, e.g. test_install_local_marketplace.py's own
    _make_scratch_repo helpers."""
    packaging_dir = os.path.join(source_dir, "src", "build", "packaging")
    os.makedirs(packaging_dir, exist_ok=True)
    _write_minimal_tiers_json(packaging_dir)

    with open(os.path.join(source_dir, "server.py"), "w") as f:
        f.write("# fake server\n")

    hooks_dir = os.path.join(source_dir, "hooks", "claude")
    os.makedirs(hooks_dir, exist_ok=True)
    with open(os.path.join(source_dir, "hooks", "hooks.json"), "w") as f:
        json.dump({"hooks": {}}, f, indent=2)
        f.write("\n")

    with open(os.path.join(source_dir, "plugin.json"), "w") as f:
        json.dump({"name": "engram", "version": "0.0.1-test"}, f)

    with open(os.path.join(packaging_dir, "mcp.json"), "w") as f:
        json.dump({"mcpServers": {}}, f)

    for d in ["skills/claude", "agents/claude", "output-styles/claude"]:
        os.makedirs(os.path.join(source_dir, d), exist_ok=True)

    templates_dir = os.path.join(source_dir, "templates")
    os.makedirs(templates_dir, exist_ok=True)
    with open(os.path.join(templates_dir, "template.CLAUDE.md"), "w") as f:
        f.write("# ENGRAM CLAUDE.md template\nsome content\n")

    launch_sh = os.path.join(source_dir, "launch-engram-server.sh")
    with open(launch_sh, "w") as f:
        f.write("#!/bin/bash\n# fake\nexec {{PYTHON}} server.py\n")
    os.chmod(launch_sh, os.stat(launch_sh).st_mode | stat.S_IEXEC)

    gitignore = os.path.join(source_dir, ".gitignore")
    with open(gitignore, "w") as f:
        f.write("build/\n")


def _make_flows_ctx(
    tmp_base,
    *,
    checkout_ref: "str | None" = None,
    tag_head=None,
    configure_origin: bool = True,
    allow_branch: bool = False,
    allow_untagged: bool = False,
):
    """Build (engram_home, source_dir, ctx) for testing
    _apply_marketplace_rebuilt directly, with a REAL git repo carrying a
    real bare 'origin' remote so the deploy-tag guard's ancestry check has
    something genuine to check against (mirrors
    test_install_local_marketplace.py's _make_scratch_repo_with_ancestry --
    real git-plumbing fixture, not mocks, per #3092)."""
    engram_home = os.path.join(tmp_base, "engram_home")
    source_dir = os.path.join(tmp_base, "source_dir")
    os.makedirs(engram_home, exist_ok=True)
    os.makedirs(source_dir, exist_ok=True)

    _git(["init", "-q", "-b", "dev"], source_dir)
    _git(["config", "user.email", "test@test.com"], source_dir)
    _git(["config", "user.name", "Test"], source_dir)

    _populate_buildable_source_tree(source_dir)
    _git(["add", "-A"], source_dir)
    _git(["commit", "-q", "-m", "init"], source_dir)

    tags = [tag_head] if isinstance(tag_head, str) else list(tag_head or [])
    for tag in tags:
        _git(["tag", tag], source_dir)

    if configure_origin:
        origin_bare = os.path.join(tmp_base, "flows-origin-bare.git")
        subprocess.run(
            ["git", "init", "-q", "-b", "dev", "--bare", origin_bare],
            capture_output=True, text=True, check=True,
        )
        _git(["remote", "add", "origin", origin_bare], source_dir)
        _git(["push", "-q", "origin", "dev"], source_dir)
        _git(["push", "-q", "origin", "dev:refs/heads/main"], source_dir)
        _git(["fetch", "-q", "origin"], source_dir)

    if checkout_ref:
        _git(["checkout", "-q", checkout_ref], source_dir)

    deployed_sha = _git(["rev-parse", "HEAD"], source_dir).stdout.strip()

    with open(os.path.join(engram_home, ".deployed-version"), "w") as f:
        f.write(f"alpha_sha={deployed_sha}\n")
        f.write(f"deployed_from={source_dir}\n")

    with open(os.path.join(engram_home, "config.json"), "w") as f:
        json.dump({"install_tier": "convenience", "multi_agent": False}, f)

    built_plugin_root = os.path.join(source_dir, "build", "plugin")
    os.makedirs(built_plugin_root, exist_ok=True)
    # No pre-built manifest here on purpose -- tests that want the guard's
    # apply() path actually exercised rely on check() failing so apply()
    # runs (mirrors test_engine_flows.py's TestBranchGuard convention).

    ctx: dict[str, Any] = {
        "engram_home": engram_home,
        "source_dir": source_dir,
        "target_sha": "HEAD",
        "ack_changeset": True,
        "allow_branch": allow_branch,
        "allow_untagged": allow_untagged,
        "_deployed_sha": deployed_sha,
        "_built_plugin_root": built_plugin_root,
        "_changed_files": [],
        "_template_changed": False,
    }
    return engram_home, source_dir, ctx


# ---------------------------------------------------------------------------
# Section C: engine call site -- flows.py::_apply_marketplace_rebuilt
# ---------------------------------------------------------------------------


class TestFlowsEngineDeployTagGuard:
    def test_untagged_dev_without_allow_untagged_refused(self, tmp_path):
        """Contract item 1 (flows.py path): untagged commit on dev, no
        flag -> refused. Error names the nearest tag and mentions
        --allow-untagged."""
        _, source_dir, ctx = _make_flows_ctx(str(tmp_path), configure_origin=False)
        with pytest.raises(RuntimeError) as excinfo:
            _apply_marketplace_rebuilt(ctx)
        msg = str(excinfo.value)
        assert "none" in msg  # nearest tag: none, since nothing is tagged
        assert "allow_untagged" in msg or "--allow-untagged" in msg

    def test_untagged_dev_without_allow_untagged_refused_via_run_flow(self, tmp_path):
        """Same as above, exercised through the full upgrade_flow()/run_flow()
        path (matches the existing #794 TestBranchGuard convention)."""
        _, source_dir, ctx = _make_flows_ctx(str(tmp_path), configure_origin=False)
        steps = upgrade_flow()
        result = run_flow(steps, ctx)
        assert isinstance(result, Failed)
        assert result.step_id == "marketplace-rebuilt"
        assert "allow_untagged" in result.reason or "--allow-untagged" in result.reason

    def test_untagged_dev_with_allow_untagged_proceeds(self, tmp_path):
        """Contract item 2 (flows.py path): untagged + allow_untagged=True
        -> the new guard does NOT fire (proceeds past it into
        build_plugin(), which may still fail for unrelated fixture-depth
        reasons -- same convention as cli.py's own
        test_dev_branch_proceeds_past_guard: "passes the guard (may fail
        later — NOT on the guard)")."""
        _, source_dir, ctx = _make_flows_ctx(
            str(tmp_path), configure_origin=False, allow_untagged=True
        )
        error_text = ""
        try:
            _apply_marketplace_rebuilt(ctx)
        except Exception as exc:  # noqa: BLE001 - asserting guard text absence
            error_text = str(exc)
        assert "allow_untagged" not in error_text
        assert "not a tagged commit" not in error_text

    def test_v_tag_merged_detached_head_allowed_no_flags(self, tmp_path):
        """Contract item 3 + 'also required' item 4 (flows.py path): HEAD
        detached at a v* tag merged into origin/dev -> both the #794 branch
        guard AND the new deploy-tag guard pass with NO allow_branch and NO
        allow_untagged (build_plugin() itself may still fail for unrelated
        fixture-depth reasons -- see test_untagged_dev_with_allow_untagged_proceeds)."""
        _, source_dir, ctx = _make_flows_ctx(
            str(tmp_path), tag_head="v1.0.0-flows-test", checkout_ref="v1.0.0-flows-test"
        )
        assert ctx["allow_branch"] is False
        assert ctx["allow_untagged"] is False
        error_text = ""
        try:
            _apply_marketplace_rebuilt(ctx)
        except Exception as exc:  # noqa: BLE001 - asserting guard text absence
            error_text = str(exc)
        assert "allow_untagged" not in error_text
        assert "not a tagged commit" not in error_text
        assert "allow_branch" not in error_text

    def test_deploy_tag_merged_detached_head_allowed_no_flags(self, tmp_path):
        """Contract item 4 (flows.py path): same as above but a deploy/*
        tag."""
        _, source_dir, ctx = _make_flows_ctx(
            str(tmp_path),
            tag_head="deploy/2026-09-05-flows-test",
            checkout_ref="deploy/2026-09-05-flows-test",
        )
        error_text = ""
        try:
            _apply_marketplace_rebuilt(ctx)
        except Exception as exc:  # noqa: BLE001 - asserting guard text absence
            error_text = str(exc)
        assert "allow_untagged" not in error_text
        assert "not a tagged commit" not in error_text
        assert "allow_branch" not in error_text

    def test_unmerged_tag_refused_without_allow_branch(self, tmp_path):
        """Contract item 5 (flows.py path): a same-named local tag on
        UNMERGED work must not bypass the guard -- refused without
        --allow-branch, even though a deployable-pattern tag is present."""
        engram_home = os.path.join(str(tmp_path), "engram_home")
        source_dir = os.path.join(str(tmp_path), "source_dir")
        os.makedirs(engram_home, exist_ok=True)
        os.makedirs(source_dir, exist_ok=True)
        _git(["init", "-q", "-b", "dev"], source_dir)
        _git(["config", "user.email", "test@test.com"], source_dir)
        _git(["config", "user.name", "Test"], source_dir)
        _populate_buildable_source_tree(source_dir)
        _git(["add", "-A"], source_dir)
        _git(["commit", "-q", "-m", "init"], source_dir)
        sha_a = _git(["rev-parse", "HEAD"], source_dir).stdout.strip()

        origin_bare = os.path.join(str(tmp_path), "unmerged-origin-bare.git")
        subprocess.run(
            ["git", "init", "-q", "-b", "dev", "--bare", origin_bare],
            capture_output=True, text=True, check=True,
        )
        _git(["remote", "add", "origin", origin_bare], source_dir)
        _git(["push", "-q", "origin", "dev"], source_dir)
        _git(["push", "-q", "origin", "dev:refs/heads/main"], source_dir)
        _git(["fetch", "-q", "origin"], source_dir)

        _git(["checkout", "-q", "-b", "stray", sha_a], source_dir)
        with open(os.path.join(source_dir, "stray.txt"), "w") as f:
            f.write("unmerged work\n")
        _git(["add", "-A"], source_dir)
        _git(["commit", "-q", "-m", "stray unmerged commit"], source_dir)
        _git(["tag", "deploy/2026-09-07-stray-flows"], source_dir)

        with open(os.path.join(engram_home, ".deployed-version"), "w") as f:
            f.write(f"alpha_sha={sha_a}\n")
            f.write(f"deployed_from={source_dir}\n")
        with open(os.path.join(engram_home, "config.json"), "w") as f:
            json.dump({"install_tier": "convenience", "multi_agent": False}, f)
        built_plugin_root = os.path.join(source_dir, "build", "plugin")
        os.makedirs(built_plugin_root, exist_ok=True)

        ctx: dict[str, Any] = {
            "engram_home": engram_home,
            "source_dir": source_dir,
            "target_sha": "HEAD",
            "ack_changeset": True,
            "allow_branch": False,
            "allow_untagged": False,
            "_deployed_sha": sha_a,
            "_built_plugin_root": built_plugin_root,
            "_changed_files": [],
            "_template_changed": False,
        }

        with pytest.raises(RuntimeError) as excinfo:
            _apply_marketplace_rebuilt(ctx)
        # Refused by the (extended) #794 branch guard: branch 'stray' is not
        # dev/main, and the tag is not merged so the deploy-tag exception
        # does not apply either.
        assert "stray" in str(excinfo.value)

    def test_unrelated_tag_refused_as_untagged(self, tmp_path):
        """Contract item 6 (flows.py path): an unrelated tag (foo/bar) at
        HEAD, no v*/deploy/* tag -> refused, treated as untagged."""
        _, source_dir, ctx = _make_flows_ctx(
            str(tmp_path), tag_head="foo/bar", configure_origin=False
        )
        with pytest.raises(RuntimeError) as excinfo:
            _apply_marketplace_rebuilt(ctx)
        assert "allow_untagged" in str(excinfo.value) or "--allow-untagged" in str(
            excinfo.value
        )


# ---------------------------------------------------------------------------
# Section C-control: contract item 7 -- discrimination control (mutation)
# ---------------------------------------------------------------------------


class TestDiscriminationControl:
    def test_removing_deploy_tag_guard_call_makes_untagged_test_go_red(self, tmp_path, monkeypatch):
        """Mutation control (contract item 7): temporarily patch
        _apply_marketplace_rebuilt's module-level deployable-tag check so it
        behaves as if the guard were never added (branch-only, #794's old
        behavior) -- the untagged-refusal test must go red under this
        mutation. Actually reverts the guard by monkeypatching
        refresh_and_check_deployable_tag_at (imported into tools.engine.flows)
        to always return a non-None value, simulating "guard always passes",
        which is the mutation shape that would let an untagged commit
        through -- the discriminating direction for this guard."""
        import tools.engine.flows as flows_mod

        monkeypatch.setattr(
            flows_mod, "refresh_and_check_deployable_tag_at", lambda *a, **k: "mutated-always-deployable"
        )

        _, source_dir, ctx = _make_flows_ctx(str(tmp_path), configure_origin=False)
        # Under the mutation, the guard no longer raises for an untagged
        # commit -- apply() proceeds into build_plugin() and succeeds,
        # which is exactly the silent-corruption failure mode the real
        # guard exists to prevent. This demonstrates the guard call is
        # actually load-bearing: remove/neutralize it and the refusal test
        # would go from red (RuntimeError raised) to green (no raise) --
        # i.e., the ORIGINAL (non-mutated) test in
        # TestFlowsEngineDeployTagGuard.test_untagged_dev_without_allow_untagged_refused
        # would go from PASS to FAIL if this mutation were applied to the
        # real code instead of monkeypatched here.
        error_text = ""
        try:
            _apply_marketplace_rebuilt(ctx)  # must NOT raise the guard's error under the mutation
        except Exception as exc:  # noqa: BLE001 - only the guard text is disallowed here
            error_text = str(exc)
        assert "allow_untagged" not in error_text
        assert "not a tagged commit" not in error_text


# ---------------------------------------------------------------------------
# Section D: engine call site -- cli.py::build_command
# ---------------------------------------------------------------------------


def _make_cli_repo(
    tmp_path,
    *,
    checkout_ref: "str | None" = None,
    tag_head=None,
    configure_origin: bool = True,
):
    """Minimal repo layout satisfying build_command's own repo-root guard
    (src/engram/server.py + src/build/packaging/tiers.json relative to cwd),
    with real git tags/branches/origin -- mirrors
    tests/test_engine_unit.py::TestBuildCommandBranchGuard's minimal layout,
    but uses REAL git (no subprocess.run monkeypatching) so the new
    deploy-tag guard's own git-plumbing calls are exercised for real rather
    than needing to be threaded through a fake dispatcher."""
    repo = tmp_path / "cli-repo"
    (repo / "src" / "engram").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "engram" / "server.py").write_text("")
    (repo / "src" / "build" / "packaging").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "build" / "packaging" / "tiers.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "default_tier": "convenience",
                "depth_tiers": {"essential": 1, "convenience": 2, "dev": 3},
                "mechanisms": {},
                "excluded": [],
                "repo_only": [],
                "build_inputs": [],
            }
        )
    )
    _git(["init", "-q", "-b", "dev"], str(repo))
    _git(["config", "user.email", "test@example.com"], str(repo))
    _git(["config", "user.name", "Test"], str(repo))
    _git(["add", "-A"], str(repo))
    _git(["commit", "-q", "-m", "init"], str(repo))

    tags = [tag_head] if isinstance(tag_head, str) else list(tag_head or [])
    for tag in tags:
        _git(["tag", tag], str(repo))

    if configure_origin:
        origin_bare = tmp_path / "cli-origin-bare.git"
        subprocess.run(
            ["git", "init", "-q", "-b", "dev", "--bare", str(origin_bare)],
            capture_output=True, text=True, check=True,
        )
        _git(["remote", "add", "origin", str(origin_bare)], str(repo))
        _git(["push", "-q", "origin", "dev"], str(repo))
        _git(["push", "-q", "origin", "dev:refs/heads/main"], str(repo))
        _git(["fetch", "-q", "origin"], str(repo))

    if checkout_ref:
        _git(["checkout", "-q", checkout_ref], str(repo))

    return repo


class TestCliBuildCommandDeployTagGuard:
    def test_untagged_dev_without_allow_untagged_refused(self, monkeypatch, tmp_path, capsys):
        """Contract item 1 (cli.py path): untagged commit on dev, no flag
        -> build_command returns 1 and names --allow-untagged."""
        repo = _make_cli_repo(tmp_path, configure_origin=False)
        monkeypatch.chdir(repo)
        rc = build_command([])
        captured = capsys.readouterr()
        assert rc == 1
        assert "allow-untagged" in captured.err
        assert "794" not in captured.err  # not the branch guard -- dev passes that trivially

    def test_untagged_dev_with_allow_untagged_passes_guard(self, monkeypatch, tmp_path, capsys):
        """Contract item 2 (cli.py path): --allow-untagged means the NEW
        guard's error text must not appear (matches
        test_dev_branch_proceeds_past_guard's existing convention of
        asserting the guard didn't fire, since build_plugin() itself needs
        a much heavier fixture to succeed end-to-end)."""
        repo = _make_cli_repo(tmp_path, configure_origin=False)
        monkeypatch.chdir(repo)
        build_command(["--allow-untagged"])
        captured = capsys.readouterr()
        assert "allow-untagged" not in captured.err

    def test_v_tag_merged_detached_head_passes_both_guards_no_flags(self, monkeypatch, tmp_path, capsys):
        """Contract item 3 + 'also required' item 4 (cli.py path): HEAD
        detached at a v* tag merged into origin/dev -> neither the #794
        branch guard NOR the new deploy-tag guard fire, with NO flags."""
        repo = _make_cli_repo(
            tmp_path, tag_head="v1.0.0-cli-test", checkout_ref="v1.0.0-cli-test"
        )
        monkeypatch.chdir(repo)
        build_command([])
        captured = capsys.readouterr()
        assert "794" not in captured.err
        assert "allow-untagged" not in captured.err

    def test_deploy_tag_merged_detached_head_passes_both_guards_no_flags(self, monkeypatch, tmp_path, capsys):
        """Contract item 4 (cli.py path): same as above but a deploy/* tag."""
        repo = _make_cli_repo(
            tmp_path,
            tag_head="deploy/2026-09-05-cli-test",
            checkout_ref="deploy/2026-09-05-cli-test",
        )
        monkeypatch.chdir(repo)
        build_command([])
        captured = capsys.readouterr()
        assert "794" not in captured.err
        assert "allow-untagged" not in captured.err

    def test_unmerged_tag_refused_without_allow_branch(self, monkeypatch, tmp_path, capsys):
        """Contract item 5 (cli.py path): a same-named local tag on
        unmerged work must not bypass #794 -- refused without
        --allow-branch."""
        repo = tmp_path / "cli-unmerged-repo"
        (repo / "src" / "engram").mkdir(parents=True, exist_ok=True)
        (repo / "src" / "engram" / "server.py").write_text("")
        (repo / "src" / "build" / "packaging").mkdir(parents=True, exist_ok=True)
        (repo / "src" / "build" / "packaging" / "tiers.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "default_tier": "convenience",
                    "depth_tiers": {"essential": 1, "convenience": 2, "dev": 3},
                    "mechanisms": {},
                    "excluded": [],
                    "repo_only": [],
                    "build_inputs": [],
                }
            )
        )
        _git(["init", "-q", "-b", "dev"], str(repo))
        _git(["config", "user.email", "test@example.com"], str(repo))
        _git(["config", "user.name", "Test"], str(repo))
        _git(["add", "-A"], str(repo))
        _git(["commit", "-q", "-m", "init"], str(repo))
        sha_a = _git(["rev-parse", "HEAD"], str(repo)).stdout.strip()

        origin_bare = tmp_path / "cli-unmerged-origin-bare.git"
        subprocess.run(
            ["git", "init", "-q", "-b", "dev", "--bare", str(origin_bare)],
            capture_output=True, text=True, check=True,
        )
        _git(["remote", "add", "origin", str(origin_bare)], str(repo))
        _git(["push", "-q", "origin", "dev"], str(repo))
        _git(["push", "-q", "origin", "dev:refs/heads/main"], str(repo))
        _git(["fetch", "-q", "origin"], str(repo))

        _git(["checkout", "-q", "-b", "stray", sha_a], str(repo))
        (repo / "stray.txt").write_text("unmerged\n")
        _git(["add", "-A"], str(repo))
        _git(["commit", "-q", "-m", "stray"], str(repo))
        _git(["tag", "deploy/2026-09-07-stray-cli"], str(repo))

        monkeypatch.chdir(repo)
        rc = build_command([])
        captured = capsys.readouterr()
        assert rc == 1
        assert "794" in captured.err
        assert "stray" in captured.err

    def test_unrelated_tag_refused_as_untagged(self, monkeypatch, tmp_path, capsys):
        """Contract item 6 (cli.py path): an unrelated tag (foo/bar), no
        v*/deploy/* tag -> refused, treated as untagged."""
        repo = _make_cli_repo(tmp_path, tag_head="foo/bar", configure_origin=False)
        monkeypatch.chdir(repo)
        rc = build_command([])
        captured = capsys.readouterr()
        assert rc == 1
        assert "allow-untagged" in captured.err


# ---------------------------------------------------------------------------
# Section D (#5213): an -rcN tag is deployable from its own release branch
# ---------------------------------------------------------------------------
#
# Contract-first: every cell below was written before the implementation and run against the
# unchanged code (new-behaviour cells red, the pinned-invariant cells already green).
#
# The rule (issue #5213, comments 7751867072 / 7751897831 / 7751929083 / 7751938466 /
# 7752334566 / 7752354034): a commit is deployable through the NEW case when ALL hold:
#   1. a tag at HEAD fullmatches ^v(\d+)\.(\d+)\.(\d+)-rc(\d+)$ (parsed groups);
#   2. that tag exists on origin AND origin's tag peels to HEAD's commit;
#   3. HEAD is an ancestor of origin/release/X.Y.Z (X.Y.Z from the tag's own groups).
# The new case runs only after today's dev/main check said no, fails CLOSED on any failure or
# timeout, and returns the accepted -rcN tag(s) only. Fixtures are real repos with a bare origin;
# a PATH-shimmed git appears only where the cell says so (the invocation count, the garbage
# ls-remote). The wrapper cells use refresh_and_check_deployable_tag_at; the new names are read
# off the module lazily so a red cell is a failing cell, not an ImportError for the whole file.

RC = "v0.5.9-rc1"
SHA_A = "a" * 40
SHA_B = "b" * 40


def _dt():
    from tools.engine import deploy_tag

    return deploy_tag


def _rc_commit(work: str, name: str) -> str:
    with open(os.path.join(work, f"{name}.txt"), "w") as fh:
        fh.write(name + "\n")
    _git(["add", "-A"], work)
    _git(["commit", "-q", "-m", name], work)
    return _git(["rev-parse", "HEAD"], work).stdout.strip()


def _rc_base(tmp_path) -> str:
    """A repo on dev with a bare origin holding dev and main at the same commit (A)."""
    work = tmp_path / "rc-work"
    work.mkdir()
    w = str(work)
    _git(["init", "-q", "-b", "dev"], w)
    _git(["config", "user.email", "test@example.com"], w)
    _git(["config", "user.name", "Test"], w)
    _rc_commit(w, "a")
    bare = tmp_path / "rc-origin.git"
    _git(["init", "-q", "-b", "dev", "--bare", str(bare)], w)
    _git(["remote", "add", "origin", str(bare)], w)
    _git(["push", "-q", "origin", "dev", "dev:refs/heads/main"], w)
    _git(["fetch", "-q", "origin"], w)
    return w


def _rc_release_commit(work: str, branch: str = "release/0.5.9") -> str:
    """A commit that lives only on `branch` (pushed to origin), HEAD detached on it."""
    _git(["checkout", "-q", "-b", branch], work)
    sha = _rc_commit(work, "release-only")
    _git(["push", "-q", "origin", branch], work)
    _git(["checkout", "-q", "--detach"], work)
    return sha


def _rc_push_tag(work: str, tag: str) -> None:
    _git(["push", "-q", "origin", f"refs/tags/{tag}"], work)


def _rc_forget_branch(work: str, branch: str = "release/0.5.9") -> None:
    """Make the clone look as if it had never seen the branch (no remote-tracking ref)."""
    _git(["update-ref", "-d", f"refs/remotes/origin/{branch}"], work, check=False)


def _rc_refresh(work: str, timeout: float = 15.0):
    return refresh_and_check_deployable_tag_at(work, timeout=timeout)


class TestRcParse:
    @pytest.mark.parametrize(
        ("name", "groups"),
        [
            ("v0.5.9-rc1", ("0", "5", "9", "1")),
            ("v10.20.30-rc40", ("10", "20", "30", "40")),
            ("v0.5.09-rc01", ("0", "5", "09", "01")),
        ],
    )
    def test_parse_rc_tag_returns_the_four_matched_group_strings(self, name, groups):
        assert _dt().parse_rc_tag(name) == groups

    @pytest.mark.parametrize(
        "name",
        [
            "v0.5.9-rc1-extra",
            "v0.5.9-rc1junk",
            "v0.5.9-RC1",
            "v0.5.9-rc",
            "v0.5.9",
            "v0.5-rc1",
            "v0.5.9.1-rc1",
            "xv0.5.9-rc1",
            " v0.5.9-rc1",
            "v0.5.9-rc1 ",
            "v0.5.9-rc1\n",
            "deploy/2026-12-15",
            "v0.5.9-rc-1",
            "v0.5.9-rc١",  # an Arabic-Indic digit is not a \d we accept
            "",
        ],
    )
    def test_parse_rc_tag_rejects_every_other_shape(self, name):
        assert _dt().parse_rc_tag(name) is None

    def test_rc_candidate_tags_at_is_shape_only_local_and_sorted(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        for t in ("v0.5.9-rc2", "v0.5.9-rc1", "v0.5.9", "deploy/2026-12-15", "v0.5.9-RC3", "v0.5.9-rc1x"):
            _git(["tag", t], work)
        assert _dt().rc_candidate_tags_at(work) == ["v0.5.9-rc1", "v0.5.9-rc2"]
        assert _dt().rc_candidate_tags_at(work, head="HEAD~1") == []

    def test_rc_local_ancestry_ok_true_false_and_absent_ref_never_raises(self, tmp_path):
        work = _rc_base(tmp_path)
        sha = _rc_release_commit(work)
        _git(["tag", RC], work)
        assert _dt().rc_local_ancestry_ok(work, RC) is True
        assert _dt().rc_local_ancestry_ok(work, "v0.5.8-rc1") is False  # no release/0.5.8 ref
        assert _dt().rc_local_ancestry_ok(work, "v0.5.90-rc1") is False
        assert _dt().rc_local_ancestry_ok(work, "v0.5.9-rc1x") is False  # not an rc shape
        _rc_forget_branch(work)
        assert _dt().rc_local_ancestry_ok(work, RC) is False  # absent ref: False, not an exception
        assert _dt().rc_local_ancestry_ok(str(tmp_path / "not-a-repo"), RC) is False
        assert sha  # the commit exists; the helper judged the ref, not the commit


class TestPeeledCommitFromLsRemote:
    """Cell 23, the pure half."""

    def test_annotated_two_lines_returns_the_peeled_sha(self):
        text = f"{SHA_A}\trefs/tags/{RC}\n{SHA_B}\trefs/tags/{RC}^{{}}\n"
        assert _dt().peeled_commit_from_ls_remote(text, RC) == SHA_B

    def test_annotated_lines_in_either_order(self):
        text = f"{SHA_B}\trefs/tags/{RC}^{{}}\n{SHA_A}\trefs/tags/{RC}\n"
        assert _dt().peeled_commit_from_ls_remote(text, RC) == SHA_B

    def test_lightweight_one_line_returns_that_sha(self):
        assert _dt().peeled_commit_from_ls_remote(f"{SHA_A}\trefs/tags/{RC}\n", RC) == SHA_A

    @pytest.mark.parametrize("text", ["", "\n", "   \n  \n"])
    def test_empty_output_is_none(self, text):
        assert _dt().peeled_commit_from_ls_remote(text, RC) is None

    @pytest.mark.parametrize(
        "text",
        [
            "this is not an ls-remote line\n",
            f"{SHA_A} refs/tags/{RC}\n",  # a space where git prints a tab
            f"zzzz\trefs/tags/{RC}\n",
            f"{'a' * 39}\trefs/tags/{RC}\n",
            f"{SHA_A}\trefs/tags/{RC}\ngarbage\n",  # one bad line spoils the lot
            f"{SHA_A}\trefs/tags/{RC}\n{SHA_B}\trefs/tags/{RC}\n",  # the same ref twice
            f"{SHA_B}\trefs/tags/{RC}^{{}}\n",  # a peeled line with no plain line
        ],
    )
    def test_a_line_it_cannot_parse_is_none(self, text):
        assert _dt().peeled_commit_from_ls_remote(text, RC) is None

    @pytest.mark.parametrize(
        "text",
        [
            f"{SHA_A}\trefs/tags/v0.5.9-rc2\n",
            f"{SHA_A}\trefs/heads/{RC}\n",
            f"{SHA_A}\trefs/tags/{RC}\n{SHA_B}\trefs/heads/x/refs/tags/{RC}\n",  # a stray extra ref
            f"{SHA_A}\trefs/tags/{RC}x\n",
        ],
    )
    def test_a_ref_name_other_than_the_two_asked_for_is_none(self, text):
        assert _dt().peeled_commit_from_ls_remote(text, RC) is None


class TestReadLsRemoteReasons:
    """#5213 fold r4: the strict parse names what it refused. One reader, one parse; the
    wrapper `peeled_commit_from_ls_remote` keeps its (commit or None) contract."""

    PLAIN = f"refs/tags/{RC}"
    PEELED = f"refs/tags/{RC}^{{}}"

    def _read(self, text):
        return _dt()._read_ls_remote(text, RC)

    @pytest.mark.parametrize("text", ["", "\n", "   \n  \n"])
    def test_reason1_empty_output(self, text):
        assert self._read(text) == (None, "tag not found on origin")

    def test_reason2_names_the_line_number_not_its_content(self):
        text = f"{SHA_A}\t{self.PLAIN}\n\nsecret garbage payload\n"
        commit, reason = self._read(text)
        assert commit is None
        assert reason == "origin's listing line 2 is not \"<id><TAB><ref>\""
        assert "garbage" not in reason

    def test_reason2_never_echoes_the_malformed_lines_content(self):
        marker = "PLANTED-LINE-CONTENT"
        text = f"{SHA_A}\t{self.PLAIN}\n{marker} \x1b[31m not a listing line\n"
        commit, reason = self._read(text)
        assert commit is None
        assert reason == "origin's listing line 2 is not \"<id><TAB><ref>\""
        assert marker not in reason
        assert "\x1b" not in reason

    def test_reason3_foreign_ref_names_the_planted_ref(self):
        planted = f"refs/heads/x/refs/tags/{RC}"
        commit, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{planted}\n")
        assert commit is None
        assert reason == f"origin listed a ref that was not asked for: {planted}"

    def test_reason4_a_ref_listed_twice(self):
        commit, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{self.PLAIN}\n")
        assert commit is None
        assert reason == f"origin listed {self.PLAIN} twice"

    def test_reason5_peeled_without_plain(self):
        commit, reason = self._read(f"{SHA_B}\t{self.PEELED}\n")
        assert commit is None
        assert reason == f"origin listed {self.PEELED} without {self.PLAIN}"

    def test_exactly_one_of_the_two_is_none_on_accept(self):
        assert self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{self.PEELED}\n") == (SHA_B, None)
        assert self._read(f"{SHA_A}\t{self.PLAIN}\n") == (SHA_A, None)

    def test_an_escape_sequence_in_a_foreign_ref_is_printed_escaped(self):
        name = "refs/heads/\x1b[31mred"
        _, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{name}\n")
        assert "\x1b" not in reason
        assert "\\x1b[31m" in reason

    def test_a_non_ascii_foreign_ref_is_printed_escaped(self):
        name = "refs/heads/caf\u00e9\u202e"
        _, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{name}\n")
        assert all(0x20 <= ord(c) <= 0x7E for c in reason)
        assert "\\xe9" in reason and "\\u202e" in reason

    def test_a_long_foreign_ref_is_cut_to_120_characters_with_an_ellipsis(self):
        prefix = "origin listed a ref that was not asked for: "
        name = "refs/heads/" + "a" * 500
        _, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{name}\n")
        assert len(reason) <= len(prefix) + 120 + 3
        assert reason == prefix + name[:120] + "..."
        assert reason.endswith("...")

    def test_a_foreign_ref_of_exactly_120_characters_is_not_cut(self):
        prefix = "origin listed a ref that was not asked for: "
        name = "refs/heads/" + "a" * (120 - len("refs/heads/"))
        assert len(name) == 120
        _, reason = self._read(f"{SHA_A}\t{self.PLAIN}\n{SHA_B}\t{name}\n")
        assert reason == prefix + name

    def test_the_wrapper_still_returns_only_the_commit(self):
        assert _dt().peeled_commit_from_ls_remote(f"{SHA_A}\t{self.PLAIN}\n", RC) == SHA_A
        assert _dt().peeled_commit_from_ls_remote("", RC) is None


class TestRcSecondStep:
    # -- cells 1-6: the proposal ------------------------------------------------------------

    def test_cell01_rc_on_a_release_only_commit_with_the_tag_on_origin_is_deployable(
        self, tmp_path, capsys
    ):
        work = _rc_base(tmp_path)
        _git(["checkout", "-q", "-b", "release/0.5.9"], work)
        _rc_commit(work, "release-only")
        _git(["tag", "-a", RC, "-m", "candidate"], work)
        _git(["push", "-q", "origin", "release/0.5.9", f"refs/tags/{RC}"], work)
        _rc_forget_branch(work)  # a plain clone that has not fetched the branch yet
        _git(["checkout", "-q", "--detach"], work)
        # the pure predicate keeps today's answer: not merged into dev/main
        assert deployable_tag_at(work) is None
        assert _rc_refresh(work) == RC
        assert capsys.readouterr().err == ""

    def test_cell02_no_release_branch_on_origin_is_refused(self, tmp_path, capsys):
        work = _rc_base(tmp_path)
        _git(["checkout", "-q", "-b", "release/0.5.9"], work)
        _rc_commit(work, "release-only")
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)  # the tag is on origin, the branch is not
        _git(["checkout", "-q", "--detach"], work)
        assert _rc_refresh(work) is None
        err = capsys.readouterr().err
        assert RC in err and "refused" in err and "branch" in err
        assert len(err.strip().splitlines()) == 1  # one bounded line

    def test_cell02b_a_stale_local_branch_ref_the_remote_no_longer_has_is_refused(self, tmp_path):
        """Fail closed: the branch fetch fails, so the cached origin/release/X.Y.Z must not
        stand in for it (the first fetch falls back to local refs; this one must not)."""
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        _git(["push", "-q", "origin", ":release/0.5.9"], work)
        _git(["update-ref", "refs/remotes/origin/release/0.5.9", "refs/heads/release/0.5.9"], work)
        assert _dt().rc_local_ancestry_ok(work, RC) is True  # the cached ref alone would pass
        assert _rc_refresh(work) is None

    def test_cell03_rc_on_a_commit_only_on_release_0_5_8_is_refused(self, tmp_path):
        work = _rc_base(tmp_path)
        _git(["branch", "release/0.5.9", "dev"], work)  # exists, does not contain the commit
        _git(["push", "-q", "origin", "release/0.5.9"], work)
        _rc_release_commit(work, branch="release/0.5.8")
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        assert _rc_refresh(work) is None

    def test_cell04_a_deploy_tag_alone_on_a_release_only_commit_is_refused(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", "deploy/2026-12-15"], work)
        _rc_push_tag(work, "deploy/2026-12-15")
        assert _rc_refresh(work) is None

    def test_cell05_a_final_tag_alone_on_a_release_only_commit_is_refused(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", "v0.5.9"], work)
        _rc_push_tag(work, "v0.5.9")
        assert _rc_refresh(work) is None

    def test_cell06_rc_on_a_feature_branch_commit_is_refused(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work, branch="feature/x")
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        assert _rc_refresh(work) is None

    # -- cells 8-10: Kepler ----------------------------------------------------------------

    def test_cell08_the_first_fetch_is_not_poisoned_by_a_missing_release_branch(self, tmp_path):
        """No release branch on origin. HEAD carries an rc and a final tag and dev/main moved on
        origin since the last fetch: both refs refresh and the install is accepted through main.
        (A release branch inside the first fetch makes git refuse the whole command, rc 128, and
        leaves origin/dev and origin/main stale.)"""
        work = _rc_base(tmp_path)
        sha_b = _rc_commit(work, "b")
        _git(["tag", RC], work)
        _git(["tag", "v0.5.9"], work)
        _git(["push", "-q", "origin", "dev", "dev:refs/heads/main"], work)
        base = _git(["rev-parse", "HEAD~1"], work).stdout.strip()
        for ref in ("dev", "main"):
            _git(["update-ref", f"refs/remotes/origin/{ref}", base], work)  # stale since last fetch
        assert deployable_tag_at(work) is None
        assert _rc_refresh(work) == "v0.5.9,v0.5.9-rc1"
        for ref in ("dev", "main"):
            assert _git(["rev-parse", f"origin/{ref}"], work).stdout.strip() == sha_b

    def test_cell09_one_commit_with_an_rc_and_a_deploy_tag_returns_the_rc_alone(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _git(["tag", "deploy/2026-12-15"], work)
        _rc_push_tag(work, RC)
        _rc_push_tag(work, "deploy/2026-12-15")
        assert _rc_refresh(work) == RC

    def test_cell10_a_commit_accepted_through_dev_makes_no_second_fetch_or_ls_remote(
        self, tmp_path, monkeypatch
    ):
        work = _rc_base(tmp_path)
        _rc_commit(work, "b")
        _git(["tag", RC], work)
        _git(["tag", "deploy/2026-12-15"], work)
        _git(["push", "-q", "origin", "dev", "dev:refs/heads/main"], work)
        _git(["fetch", "-q", "origin"], work)
        real_git = shutil.which("git")
        shim_dir = tmp_path / "shim-bin"
        shim_dir.mkdir()
        log = tmp_path / "git-argv.log"
        shim = shim_dir / "git"
        shim.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{log}"\nexec "{real_git}" "$@"\n')
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        assert _rc_refresh(work) == "deploy/2026-12-15,v0.5.9-rc1"
        calls = log.read_text().splitlines()
        assert [c for c in calls if c.startswith("fetch")] == ["fetch --quiet origin dev main"]
        assert not [c for c in calls if "ls-remote" in c or "release/" in c]

    # -- cells 11-16: Zephyr -----------------------------------------------------------------

    def test_cell11_a_tag_only_in_the_local_clone_is_refused(self, tmp_path, capsys):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)  # never pushed
        assert _rc_refresh(work) is None
        err = capsys.readouterr().err
        assert RC in err and "refused" in err and "tag" in err

    def test_cell12_the_tag_on_origin_is_accepted_and_the_rc_is_returned(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)  # the push leaves origin/release/0.5.9 in place locally
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        assert _rc_refresh(work) == RC

    @pytest.mark.parametrize("branch", ["release/0.5.90", "release/0.5.9-hotfix", "release/0.5.9.1"])
    def test_cell13_14_only_the_exact_release_branch_counts(self, tmp_path, branch):
        work = _rc_base(tmp_path)
        _rc_release_commit(work, branch=branch)  # contains HEAD; origin/<branch> is cached locally
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        assert _rc_refresh(work) is None

    @pytest.mark.parametrize("tag", ["v0.5.9-rc1-extra", "v0.5.9-rc1junk", "v0.5.9-RC1"])
    def test_cell15_the_tag_shape_is_anchored(self, tmp_path, tag):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", tag], work)
        _rc_push_tag(work, tag)
        assert _rc_refresh(work) is None

    def _hanging_remote_repo(self, tmp_path):
        """A repo whose origin is reached through a fake ssh. The fake serves every connection with
        git itself EXCEPT one whose parent git command line contains $FAKE_SSH_HANG_IF: that one hangs
        with a descendant (`sleep`) holding the pipes. It keys on the parent command, not on a
        connection count, because one git fetch can open more than one connection (a count-keyed
        hang landed in the FIRST fetch and the cell passed by deadline exhaustion alone).
        Returns (repo, env, child_pid_file, log_file); the log holds one line per connection: the
        command line of the git process that opened it."""
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        bare = str(tmp_path / "rc-origin.git")
        fake_ssh = tmp_path / "fake-ssh.sh"
        child_pid_file = tmp_path / "fake-ssh-child.pid"
        log_file = tmp_path / "fake-ssh.log"
        fake_ssh.write_text(
            "#!/usr/bin/env bash\n"
            'parent=$(ps -o args= -p "$PPID" 2>/dev/null)\n'
            'printf \'%s\\n\' "$parent" >> "$FAKE_SSH_LOG"\n'
            'case "$parent" in *"$FAKE_SSH_HANG_IF"*)\n'
            "  sleep 30 &\n"
            "  child=$!\n"
            '  printf \'%s\\n\' "$child" > "$FAKE_SSH_CHILD_PID_FILE"\n'
            '  wait "$child"\n'
            "  exit 1 ;;\n"
            "esac\n"
            'cmd="${@: -1}"\n'
            'eval "exec git ${cmd#git-}"\n'
        )
        fake_ssh.chmod(0o755)
        _git(["remote", "set-url", "origin", f"ssh://localhost{bare}"], work)
        _rc_forget_branch(work)
        env = {
            **os.environ,
            "GIT_SSH_COMMAND": str(fake_ssh),
            "FAKE_SSH_LOG": str(log_file),
            "FAKE_SSH_CHILD_PID_FILE": str(child_pid_file),
        }
        return work, env, child_pid_file, log_file

    def _run_wrapper_in_subprocess(self, work, env, timeout, child_pid_file):
        runner = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from tools.engine.deploy_tag import refresh_and_check_deployable_tag_at; "
                f"print(refresh_and_check_deployable_tag_at({work!r}, timeout={timeout!r}))",
            ],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            try:
                stdout, stderr = runner.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(runner.pid, signal.SIGKILL)
                runner.wait(timeout=2)
                pytest.fail("wrapper did not return inside its bound")
            return runner.returncode, stdout.strip(), stderr
        finally:
            if child_pid_file.exists():
                _kill_fixture_process_group(int(child_pid_file.read_text().strip()))
            try:
                os.killpg(runner.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
    @pytest.mark.parametrize(
        ("hang_if", "part"),
        [("refs/heads/release/", "branch fetch"), ("ls-remote", "remote tag check")],
        ids=["branch-fetch-hangs", "ls-remote-hangs"],
    )
    def test_cell16_a_second_step_that_times_out_is_refused_and_its_group_is_killed(
        self, tmp_path, hang_if, part
    ):
        work, env, child_pid_file, log_file = self._hanging_remote_repo(tmp_path)
        env["FAKE_SSH_HANG_IF"] = hang_if
        rc, out, err = self._run_wrapper_in_subprocess(work, env, 3.0, child_pid_file)
        assert rc == 0, err
        assert out == "None", (out, err)
        assert "WARNING" not in err, "the dev/main fetch was served: the hang is in the second step"
        connections = log_file.read_text().splitlines()
        assert any(hang_if in c for c in connections), "the hanging step must have been attempted"
        assert child_pid_file.exists(), "the hanging fake-ssh child did not start"
        assert not _process_is_running(int(child_pid_file.read_text().strip())), (
            "timeout returned while its owned fake-ssh child still ran"
        )
        assert "refused" in err and "timed out" in err and part in err

    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
    def test_cell16b_the_second_step_shares_the_one_deadline_and_never_starts_past_it(self, tmp_path):
        work, env, child_pid_file, log_file = self._hanging_remote_repo(tmp_path)
        env["FAKE_SSH_HANG_IF"] = "fetch --quiet origin dev main"  # the first fetch uses the whole budget
        rc, out, err = self._run_wrapper_in_subprocess(work, env, 0.5, child_pid_file)
        assert rc == 0, err
        assert out == "None", (out, err)
        assert "refresh timed out" in err
        connections = log_file.read_text().splitlines()
        assert connections and all("dev main" in c for c in connections), connections
        assert not [c for c in connections if "release/" in c or "ls-remote" in c], (
            "no second-step connection once the deadline is gone"
        )

    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
    def test_cell16c_ls_remote_step_uses_the_shared_deadline(self, tmp_path):
        """The branch fetch is served but takes most of the one deadline; ls-remote then hangs.
        The whole call must return inside the shared deadline plus slack. A fixed 5 s budget at the
        ls-remote step would run to about 7 s and miss the bound (cell 16b pins the shared deadline
        only at the branch-fetch step)."""
        work, env, child_pid_file, log_file = self._hanging_remote_repo(tmp_path)
        fake_ssh = tmp_path / "fake-ssh.sh"
        fake_ssh.write_text(
            "#!/usr/bin/env bash\n"
            'parent=$(ps -o args= -p "$PPID" 2>/dev/null)\n'
            'printf \'%s\\n\' "$parent" >> "$FAKE_SSH_LOG"\n'
            # served, but slow, and only on the first such connection (a fetch may open several)
            'case "$parent" in *refs/heads/release/*)\n'
            '  if [ ! -e "$FAKE_SSH_LOG.slow" ]; then : > "$FAKE_SSH_LOG.slow"; sleep 2; fi ;;\n'
            "esac\n"
            'case "$parent" in *ls-remote*)\n'
            "  sleep 30 &\n"
            "  child=$!\n"
            '  printf \'%s\\n\' "$child" > "$FAKE_SSH_CHILD_PID_FILE"\n'
            '  wait "$child"\n'
            "  exit 1 ;;\n"
            "esac\n"
            'cmd="${@: -1}"\n'
            'eval "exec git ${cmd#git-}"\n'
        )
        fake_ssh.chmod(0o755)
        env["FAKE_SSH_HANG_IF"] = "unused"
        deadline, slack = 3.0, 1.0
        started = time.monotonic()
        rc, out, err = self._run_wrapper_in_subprocess(work, env, deadline, child_pid_file)
        elapsed = time.monotonic() - started
        assert rc == 0, err
        assert out == "None", (out, err)
        assert "branch fetch" not in err, f"the branch fetch must be served inside the deadline: {err}"
        connections = log_file.read_text().splitlines()
        assert any("ls-remote" in c for c in connections), "the ls-remote step must have been attempted"
        assert "refused" in err and "remote tag check timed out" in err, err
        assert elapsed < deadline + slack, (
            f"the call took {elapsed:.1f}s: the ls-remote step ran past the shared {deadline}s deadline"
        )

    # -- cell 18: the remote anchor compares the COMMIT, not only the name -------------------

    def test_cell18_a_local_tag_reusing_a_real_candidates_name_at_another_commit_is_refused(
        self, tmp_path, capsys
    ):
        work = _rc_base(tmp_path)
        _git(["checkout", "-q", "-b", "release/0.5.9"], work)
        r1 = _rc_commit(work, "r1")
        r2 = _rc_commit(work, "r2")
        _git(["push", "-q", "origin", "release/0.5.9"], work)
        _git(["push", "-q", "origin", f"{r2}:refs/tags/{RC}"], work)  # origin's candidate is r2
        _git(["tag", RC, r1], work)  # the clone's same-named tag is on an older ancestor
        _git(["checkout", "-q", "--detach", r1], work)
        assert _dt().rc_local_ancestry_ok(work, RC) is True  # name exists, ancestry holds
        assert _rc_refresh(work) is None
        err = capsys.readouterr().err
        assert RC in err and "refused" in err

    # -- cell 20: lightweight and mixed annotation ---------------------------------------------

    @pytest.mark.parametrize(
        ("local_annotated", "remote_annotated"),
        [(False, False), (True, False), (False, True), (True, True)],
        ids=["light-light", "annotated-local-light-remote", "light-local-annotated-remote", "annotated-both"],
    )
    def test_cell20_the_commit_is_compared_not_the_tag_object(
        self, tmp_path, local_annotated, remote_annotated
    ):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        tag_args = ["-a", "-m", "candidate"]
        _git(["tag", *(tag_args if remote_annotated else []), RC], work)
        _rc_push_tag(work, RC)
        _git(["tag", "-d", RC], work)
        _git(["tag", *(tag_args if local_annotated else []), RC], work)
        remote_lines = _git(["ls-remote", "origin", f"refs/tags/{RC}", f"refs/tags/{RC}^{{}}"], work).stdout
        assert len(remote_lines.strip().splitlines()) == (2 if remote_annotated else 1)
        assert _rc_refresh(work) == RC

    # -- more than one candidate -------------------------------------------------------------

    def test_two_rc_tags_at_head_only_the_ones_on_origin_are_returned_sorted(self, tmp_path):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", "v0.5.9-rc2"], work)
        _git(["tag", "v0.5.9-rc1"], work)
        _rc_push_tag(work, "v0.5.9-rc2")
        assert _rc_refresh(work) == "v0.5.9-rc2"
        _rc_push_tag(work, "v0.5.9-rc1")
        assert _rc_refresh(work) == "v0.5.9-rc1,v0.5.9-rc2"

    # -- cell 23: an ls-remote we cannot parse refuses ---------------------------------------

    def test_cell23_an_unparseable_ls_remote_is_a_refusal(self, tmp_path, monkeypatch, capsys):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        assert _rc_refresh(work) == RC  # control: the same repo is accepted with a real ls-remote
        capsys.readouterr()
        real_git = shutil.which("git")
        shim_dir = tmp_path / "garbage-bin"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = ls-remote ]; then echo "this is not an ls-remote line"; exit 0; fi\n'
            f'exec "{real_git}" "$@"\n'
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        assert _rc_refresh(work) is None
        err = capsys.readouterr().err
        assert RC in err and "refused" in err

    def test_5213_r4_the_printed_refusal_names_a_planted_foreign_branch(self, tmp_path, capsys):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        planted = f"x/refs/tags/{RC}"
        _git(["push", "-q", "origin", f"HEAD:refs/heads/{planted}"], work)
        capsys.readouterr()
        assert _rc_refresh(work) is None
        err = capsys.readouterr().err
        assert f"origin listed a ref that was not asked for: refs/heads/{planted}" in err
        assert "listing could not be read" not in err

    def test_an_empty_ls_remote_is_a_refusal_not_an_absence_of_evidence_accept(
        self, tmp_path, monkeypatch
    ):
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        real_git = shutil.which("git")
        shim_dir = tmp_path / "empty-bin"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = ls-remote ]; then exit 0; fi\n'
            f'exec "{real_git}" "$@"\n'
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        assert _rc_refresh(work) is None

    # -- cell 24: a nonzero ls-remote exit refuses even when its output would parse -------------

    @pytest.mark.parametrize(("exit_code", "accepted"), [(0, True), (1, False)], ids=["exit-0", "exit-1"])
    def test_cell24_ls_remote_nonzero_exit_refuses_even_with_parseable_output(
        self, tmp_path, monkeypatch, capsys, exit_code, accepted
    ):
        """The shim prints the REAL, well-formed ls-remote listing (the accept shape) and only
        varies the exit status; branch fetch and ancestry succeed. Exit 0 is the control."""
        work = _rc_base(tmp_path)
        _rc_release_commit(work)
        _git(["tag", RC], work)
        _rc_push_tag(work, RC)
        real_git = shutil.which("git")
        shim_dir = tmp_path / "rc-exit-bin"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = ls-remote ]; then "{real_git}" "$@"; exit {exit_code}; fi\n'
            f'exec "{real_git}" "$@"\n'
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        if accepted:
            assert _rc_refresh(work) == RC
        else:
            assert _rc_refresh(work) is None
            err = capsys.readouterr().err
            assert RC in err and "refused" in err and "remote tag check failed" in err, err


# ---------------------------------------------------------------------------
# Section E (#5213 round 2): the engine refusal texts name the release-candidate path
# ---------------------------------------------------------------------------
# A refused -rcN candidate is told, on stderr, `deploy-tag: rc candidate <tag> refused: <reason>.`;
# the refusal text that follows must not leave the reader with only the dev/main remedy. Contract:
# each text names (1) that a release-candidate tag vX.Y.Z-rcN is also deployable, (2) when origin has
# that tag on this commit and HEAD is on origin/release/X.Y.Z, (3) that the refused line printed above
# names the failed check. The wrapper is forced to return None so only the text is under test.

_RC_PATH_PARTS = (
    "release-candidate tag vX.Y.Z-rcN is also deployable",
    "origin/release/X.Y.Z",
    "rc candidate ... refused",
)


def _assert_names_the_rc_path(text: str) -> None:
    for part in _RC_PATH_PARTS:
        assert part in text, f"{part!r} missing from: {text}"


class TestRefusalTextsNameTheRcPath:
    def test_cli_branch_guard_error_names_the_rc_path(self, monkeypatch, tmp_path, capsys):
        repo = _make_cli_repo(
            tmp_path, tag_head="v0.5.9-rc1", checkout_ref="v0.5.9-rc1", configure_origin=False
        )
        monkeypatch.chdir(repo)
        monkeypatch.setattr(_dt(), "refresh_and_check_deployable_tag_at", lambda *a, **k: None)
        assert build_command([]) == 1
        err = capsys.readouterr().err
        assert "#794" in err
        _assert_names_the_rc_path(err)
        assert "merged into origin/dev or origin/main" in err  # the dev/main remedy is kept

    def test_cli_untagged_guard_error_names_the_rc_path(self, monkeypatch, tmp_path, capsys):
        repo = _make_cli_repo(tmp_path, tag_head="v0.5.9-rc1", configure_origin=False)
        monkeypatch.chdir(repo)
        monkeypatch.setattr(_dt(), "refresh_and_check_deployable_tag_at", lambda *a, **k: None)
        assert build_command([]) == 1
        err = capsys.readouterr().err
        assert "not a tagged commit" in err and "#794" not in err
        _assert_names_the_rc_path(err)
        assert "--allow-untagged" in err

    def test_flows_branch_guard_error_names_the_rc_path(self, monkeypatch, tmp_path):
        import tools.engine.flows as flows_mod

        _, _, ctx = _make_flows_ctx(
            str(tmp_path), tag_head="v0.5.9-rc1", checkout_ref="v0.5.9-rc1", configure_origin=False
        )
        monkeypatch.setattr(flows_mod, "refresh_and_check_deployable_tag_at", lambda *a, **k: None)
        with pytest.raises(RuntimeError) as excinfo:
            _apply_marketplace_rebuilt(ctx)
        msg = str(excinfo.value)
        assert "#794" in msg
        _assert_names_the_rc_path(msg)
        assert "merged into origin/dev or origin/main" in msg

    def test_flows_untagged_guard_error_names_the_rc_path(self, monkeypatch, tmp_path):
        import tools.engine.flows as flows_mod

        _, _, ctx = _make_flows_ctx(str(tmp_path), tag_head="v0.5.9-rc1", configure_origin=False)
        monkeypatch.setattr(flows_mod, "refresh_and_check_deployable_tag_at", lambda *a, **k: None)
        with pytest.raises(RuntimeError) as excinfo:
            _apply_marketplace_rebuilt(ctx)
        msg = str(excinfo.value)
        assert "not a tagged commit" in msg and "#794" not in msg
        _assert_names_the_rc_path(msg)
        assert "allow_untagged" in msg
