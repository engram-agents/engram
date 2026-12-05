"""#5017 part C: ``backup_remote_repair.py --squash-unpushed``.

A seat whose unpushed commits carry an oversize blob cannot push.  The mode squashes those commits into ONE
commit of the current tree, keeps the old tip on a local-only ref, and moves the branch with a compare-and-swap
(it never touches the index, so a commit that lands meanwhile makes the swap refuse and loses nothing).

Real tmp repos and a bare tmp remote; no git mocks.  Cells (the numbers follow the spec):

  1   happy path (status file `error`, i.e. a timed-out push): HEAD^ == upstream, tree kept, kept ref, push works
  2   no oversize blob in @{u}..HEAD -> exit 6 whatever the status file says; the happy path with the file absent
  3   drainer lock held by another process -> exit 7, nothing changed
  4   behind 1 / no shared history -> exit 3 (upstream not an ancestor); ahead 0 -> exit 0 "nothing to squash"
  5   a staged change survives untouched
  6   oversize blob in HEAD's own tree -> exit 4 naming the path
  7   --dry-run prints the plan, changes nothing
  8   commit-tree failure (no identity) -> exit 1, no kept ref left
  8b  race: a commit lands between reading OLD and the swap -> exit 8, nothing lost, rerun succeeds
  9   the #4205 rewrite guard installed: happy path passes; a hand-made rewrite of a pushed commit still refuses
  10  --repair after a squash is not blocked by the kept ref's oversize blob
  11  stage_split_dump's refusal reason says "left tracked" only when knowledge.sql is tracked
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "src" / "engram" / "tools" / "backup_remote_repair.py"
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.append(_SRC_ENGRAM)

STATUS = "backup-push-status.json"
LIMIT = 1000
BIG = 3000
KEPT_NS = "refs/engram/pre-squash/"
LOCK_REL = Path("db-backup") / ".pending" / "drainer.lock"


def git(cwd, *args, check=True, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env)
    if check:
        assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r


def out(cwd, *args):
    return git(cwd, *args).stdout.strip()


def run(home, *args, env_extra=None, drop=()):
    env = {k: v for k, v in os.environ.items() if k != "ENGRAM_HOME" and k not in drop}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(TOOL), "--home", str(home), *args],
                          capture_output=True, text=True, env=env)


def squash(home, *extra, **kw):
    return run(home, "--squash-unpushed", "--max-blob-bytes", str(LIMIT), *extra, **kw)


def snapshot(h):
    """Everything a refusal must leave alone: every ref, HEAD, the index, the working-tree status."""
    return {
        "refs": out(h, "for-each-ref", "--format=%(refname) %(objectname)"),
        "head": out(h, "rev-parse", "HEAD"),
        "index": out(h, "ls-files", "-s"),
        "cached": git(h, "diff", "--cached").stdout,
        "status": out(h, "status", "--porcelain"),
    }


def kept_refs(h):
    return [ln for ln in out(h, "for-each-ref", "--format=%(refname)", KEPT_NS).splitlines() if ln]


def blob(n, tag):
    return (tag * n)[:n]


def make_seat(tmp_path, *, big_in_range=True, big_in_head=False, local_commits=True, with_status="error"):
    """A tmp ENGRAM_HOME with a bare origin.  Remote has A.  Local has B, C, D on top (when local_commits):
    B and C hold a blob over LIMIT (when big_in_range); D's tree holds none unless big_in_head.
    -> (home, bare, {"A": sha, "B": sha, "C": sha, "D": sha})."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "-q", "--bare", "-b", "master")
    h = tmp_path / "home"
    h.mkdir()
    git(h, "init", "-q", "-b", "master")
    git(h, "config", "user.email", "t@example.invalid")
    git(h, "config", "user.name", "t")
    git(h, "config", "commit.gpgsign", "false")
    git(h, "remote", "add", "origin", str(bare))
    (h / "a.txt").write_text("a\n")
    git(h, "add", "a.txt")
    git(h, "commit", "-q", "-m", "A")
    git(h, "push", "-q", "-u", "origin", "master")
    shas = {"A": out(h, "rev-parse", "HEAD")}
    if local_commits:
        (h / "big.bin").write_text(blob(BIG if big_in_range else 10, "x"))
        git(h, "add", "big.bin")
        git(h, "commit", "-q", "-m", "B")
        shas["B"] = out(h, "rev-parse", "HEAD")
        (h / "big.bin").write_text(blob(BIG + 7 if big_in_range else 11, "y"))
        git(h, "commit", "-q", "-am", "C")
        shas["C"] = out(h, "rev-parse", "HEAD")
        if big_in_head:
            (h / "big.bin").write_text(blob(BIG + 9, "z"))
        else:
            git(h, "rm", "-q", "big.bin")
        (h / "a.txt").write_text("a2\n")
        git(h, "add", "-A")
        git(h, "commit", "-q", "-m", "D")
        shas["D"] = out(h, "rev-parse", "HEAD")
    if with_status is not None:
        (h / STATUS).write_text(json.dumps({"result": with_status}))
        git(h, "config", "--local", "core.excludesFile", os.devnull)
        (h / ".git" / "info" / "exclude").write_text(STATUS + "\n")
    return h, bare, shas


def oversize_in_history(repo, rev_args):
    revs = out(repo, "rev-list", "--objects", *rev_args)
    r = subprocess.run(["git", "cat-file", "--batch-check=%(objecttype) %(objectsize) %(rest)"], cwd=repo, input=revs,
                       capture_output=True, text=True)
    return [ln for ln in r.stdout.splitlines()
            if ln.startswith("blob ") and int(ln.split()[1]) > LIMIT]


# ── 1 and 2: the happy path, and the gate on the fact ──────────────────────────────────────────────
@pytest.mark.parametrize("status", ["error", None, "rejected-size", "ok"])
def test_1_happy_path_squashes_to_one_commit_and_the_push_then_works(tmp_path, status):
    h, bare, s = make_seat(tmp_path, with_status=status)
    assert oversize_in_history(h, ["origin/master..HEAD"]), "fixture must hold an oversize blob in the range"
    r = squash(h)
    assert r.returncode == 0, r.stdout + r.stderr
    new = out(h, "rev-parse", "HEAD")
    assert new not in s.values()
    assert out(h, "rev-parse", "HEAD^") == s["A"]
    assert out(h, "rev-parse", "HEAD^{tree}") == out(h, "rev-parse", f"{s['D']}^{{tree}}")
    kept = kept_refs(h)
    assert len(kept) == 1 and kept[0].startswith(KEPT_NS)
    assert out(h, "rev-parse", kept[0]) == s["D"]
    msg = out(h, "log", "-1", "--format=%B")
    assert "squashed 3 commits" in msg and f"{s['A'][:8]}..{s['D'][:8]}" in msg
    assert kept[0] in msg and "#5017" in msg
    assert new in r.stdout and kept[0] in r.stdout and "bytes" in r.stdout and "push origin HEAD" in r.stdout
    assert not oversize_in_history(h, ["origin/master..HEAD"])
    assert not (h / "db-backup").exists()  # no .pending here: the courtesy lock creates nothing
    # the mode does not push and does not edit the status file
    assert out(bare, "rev-parse", "master") == s["A"]
    if status is not None:
        assert json.loads((h / STATUS).read_text()) == {"result": status}
    git(h, "push", "-q", "origin", "HEAD")
    assert out(bare, "rev-parse", "master") == new
    assert not oversize_in_history(bare, ["master"])


def test_1_the_status_file_result_is_printed_as_context_only(tmp_path):
    h, _, _ = make_seat(tmp_path, with_status="error")
    assert "error" in squash(h).stdout
    h2, _, _ = make_seat(tmp_path / "x", with_status=None) if (tmp_path / "x").mkdir() is None else (None, None, None)
    assert "absent" in squash(h2).stdout


@pytest.mark.parametrize("status", ["error", "rejected-size", None, "ok"])
def test_2_no_oversize_blob_in_range_exits_6_whatever_the_status_file_says(tmp_path, status):
    h, _, _ = make_seat(tmp_path, big_in_range=False, with_status=status)
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 6, r.stdout + r.stderr
    assert "no oversize blob in the unpushed commits" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)


# ── 3 and 4: refusals before the gate ──────────────────────────────────────────────────────────────
def test_3_drainer_lock_held_by_another_process_exits_7_and_changes_nothing(tmp_path):
    h, _, _ = make_seat(tmp_path)
    lock = h / LOCK_REL
    lock.parent.mkdir(parents=True)
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = snapshot(h)
        r = squash(h)
        assert r.returncode == 7, r.stdout + r.stderr
        assert "drain" in r.stderr.lower()
        assert snapshot(h) == before and not kept_refs(h)
    finally:
        os.close(fd)
    assert squash(h).returncode == 0  # the lock freed: it runs


def test_4_behind_exits_3_and_ahead_zero_says_nothing_to_squash(tmp_path):
    h, bare, s = make_seat(tmp_path)
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "config", "user.email", "o@example.invalid")
    git(other, "config", "user.name", "o")
    (other / "o.txt").write_text("o\n")
    git(other, "add", "o.txt")
    git(other, "commit", "-q", "-m", "elsewhere")
    git(other, "push", "-q", "origin", "master")
    git(h, "fetch", "-q", "origin")
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "not an ancestor" in r.stderr and "(behind 1): use --repair first" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)

    h2, _, _ = make_seat(tmp_path / "y", local_commits=False) if (tmp_path / "y").mkdir() is None else (None,) * 3
    before = snapshot(h2)
    r = squash(h2)
    assert r.returncode == 0 and "nothing to squash" in r.stdout, r.stdout + r.stderr
    assert snapshot(h2) == before and not kept_refs(h2)


def test_1_a_branch_without_an_upstream_exits_1(tmp_path):
    h, _, _ = make_seat(tmp_path)
    git(h, "branch", "--unset-upstream")
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 1 and "upstream" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)


def test_4_an_upstream_with_no_shared_history_exits_3_and_changes_nothing(tmp_path):
    h, _, _ = make_seat(tmp_path)
    tree = subprocess.run(["git", "mktree"], cwd=h, capture_output=True, text=True,
                                                         input="").stdout.strip()
    unrelated = out(h, "commit-tree", tree, "-m", "unrelated")
    git(h, "update-ref", "refs/remotes/origin/master", unrelated)
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "not an ancestor" in r.stderr and "use --repair first" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)


# ── 5: the index is never read or written ──────────────────────────────────────────────────────────
def test_5_a_staged_change_survives_the_squash_untouched(tmp_path):
    h, _, s = make_seat(tmp_path)
    (h / "staged.txt").write_text("staged\n")
    (h / "a.txt").write_text("a3\n")
    git(h, "add", "staged.txt", "a.txt")
    (h / "untracked.txt").write_text("u\n")
    cached, index, status = git(h, "diff", "--cached").stdout, out(h, "ls-files", "-s"), out(h, "status", "--porcelain")
    r = squash(h)
    assert r.returncode == 0, r.stdout + r.stderr
    assert out(h, "rev-parse", "HEAD^{tree}") == out(h, "rev-parse", f"{s['D']}^{{tree}}")  # not the index
    assert git(h, "diff", "--cached").stdout == cached
    assert out(h, "ls-files", "-s") == index
    assert out(h, "status", "--porcelain") == status
    assert (h / "untracked.txt").read_text() == "u\n"


# ── 6 and 7 ─────────────────────────────────────────────────────────────────────────────────────────
def test_6_an_oversize_blob_in_heads_own_tree_exits_4_naming_the_path(tmp_path):
    h, _, _ = make_seat(tmp_path, big_in_head=True)
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 4, r.stdout + r.stderr
    assert "big.bin" in r.stderr + r.stdout
    assert snapshot(h) == before and not kept_refs(h)


def test_7_dry_run_prints_the_plan_and_changes_nothing(tmp_path):
    h, _, s = make_seat(tmp_path)
    before = snapshot(h)
    r = squash(h, "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    for want in ("master", "origin/master", "3", s["D"][:8], KEPT_NS):
        assert want in r.stdout, (want, r.stdout)
    assert snapshot(h) == before and not kept_refs(h)


# ── 8 and 8b: the compare-and-swap ──────────────────────────────────────────────────────────────────
def test_8_commit_tree_failure_exits_1_with_no_kept_ref_left(tmp_path):
    h, _, _ = make_seat(tmp_path)
    git(h, "config", "--unset", "user.email")
    git(h, "config", "--unset", "user.name")
    git(h, "config", "user.useConfigOnly", "true")
    before = snapshot(h)
    nullcfg = str(tmp_path / "nocfg")
    Path(nullcfg).write_text("")
    r = squash(h, env_extra={"GIT_CONFIG_GLOBAL": nullcfg, "GIT_CONFIG_NOSYSTEM": "1"},
               drop=("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "commit-tree failed" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)


def _load_tool():
    spec = importlib.util.spec_from_file_location("backup_remote_repair_5017c", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_8b_a_commit_landing_before_the_swap_exits_8_loses_nothing_and_a_rerun_succeeds(tmp_path, monkeypatch, capsys):
    h, _, s = make_seat(tmp_path)
    mod = _load_tool()
    real = mod._git
    landed = {}

    def racing(home, *args, **kw):
        if args[:1] == ("update-ref",) and "-d" not in args and any(a.startswith("refs/heads/") for a in args) \
                and not landed:
            git(home, "commit", "-q", "--allow-empty", "-m", "landed meanwhile")
            landed["sha"] = out(home, "rev-parse", "HEAD")
        return real(home, *args, **kw)

    monkeypatch.setattr(mod, "_git", racing)
    argv = ["--squash-unpushed", "--home", str(h), "--max-blob-bytes", str(LIMIT)]
    rc = mod.main(argv)
    cap = capsys.readouterr()
    assert rc == 8, cap.out + cap.err
    assert "branch moved" in cap.err
    assert landed and out(h, "rev-parse", "HEAD") == landed["sha"]  # nothing lost
    assert out(h, "rev-parse", "HEAD~1") == s["D"]
    assert not kept_refs(h)
    rc = mod.main(argv)
    cap = capsys.readouterr()
    assert rc == 0, cap.out + cap.err
    assert out(h, "rev-parse", "HEAD^") == s["A"]
    assert out(h, "rev-parse", "HEAD^{tree}") == out(h, "rev-parse", f"{landed['sha']}^{{tree}}")
    assert len(kept_refs(h)) == 1


def test_8c_a_save_landing_right_after_the_swap_is_not_a_verification_failure(tmp_path, monkeypatch, capsys):
    """The sync snapshot path takes no lock, so a save can commit on top of the new commit between the swap and the
    verify.  The squash is still correct: the verify checks the new commit is ON the branch, not that it IS the tip."""
    h, _, s = make_seat(tmp_path)
    mod = _load_tool()
    real = mod._git
    landed = {}

    def after(home, *args, **kw):
        r = real(home, *args, **kw)
        if args[:1] == ("update-ref",) and "-d" not in args and any(a.startswith("refs/heads/") for a in args) \
                and r.returncode == 0 and not landed:
            git(home, "commit", "-q", "--allow-empty", "-m", "saved right after the swap")
            landed["sha"] = out(home, "rev-parse", "HEAD")
        return r

    monkeypatch.setattr(mod, "_git", after)
    rc = mod.main(["--squash-unpushed", "--home", str(h), "--max-blob-bytes", str(LIMIT)])
    cap = capsys.readouterr()
    assert rc == 0 and "verification FAILED" not in cap.err, cap.out + cap.err
    assert landed and out(h, "rev-parse", "HEAD") == landed["sha"]
    assert out(h, "rev-parse", "HEAD~2") == s["A"]  # landed -> squash -> A


def test_8d_a_swap_refused_by_a_hook_with_the_branch_unmoved_exits_1_and_leaves_no_kept_ref(tmp_path):
    h, _, s = make_seat(tmp_path)
    hook = h / ".git" / "hooks" / "reference-transaction"
    hook.write_text('#!/bin/sh\n[ "$1" = "prepared" ] || exit 0\n'
                    'while read -r old new ref; do case "$ref" in refs/heads/*) echo "test hook: no" >&2; exit 1;; '
                    'esac; done\nexit 0\n')
    hook.chmod(0o755)
    r = squash(h)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "branch update was refused" in r.stderr and "test hook: no" in r.stderr
    assert out(h, "rev-parse", "HEAD") == s["D"] and not kept_refs(h)


def test_3b_a_symlinked_drainer_lock_is_a_clean_refusal_not_a_traceback(tmp_path):
    h, _, _ = make_seat(tmp_path)
    (h / "db-backup" / ".pending").mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.write_text("")
    (h / LOCK_REL).symlink_to(target)
    git(h, "config", "--local", "core.excludesFile", os.devnull)
    with open(h / ".git" / "info" / "exclude", "a") as f:
        f.write("db-backup/\n")
    before = snapshot(h)
    r = squash(h)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr and "drainer lock" in r.stderr
    assert snapshot(h) == before and not kept_refs(h)


def test_10_a_squash_commit_with_the_wrong_tree_fails_verification_and_the_branch_is_not_moved_back(
        tmp_path, monkeypatch, capsys):
    """A plausible-wrong commit-tree (the empty tree instead of the old tip's) must be caught by the verify step:
    exit 1, everything printed, and the branch is NOT moved back (the kept ref still holds the old tip)."""
    h, _, s = make_seat(tmp_path)
    mod = _load_tool()
    real = mod._git
    empty = subprocess.run(["git", "mktree"], cwd=h, capture_output=True, text=True, input="").stdout.strip()

    def wrong(home, *args, **kw):
        if args[:1] == ("commit-tree",):
            args = (args[0], empty, *args[2:])
        return real(home, *args, **kw)

    monkeypatch.setattr(mod, "_git", wrong)
    rc = mod.main(["--squash-unpushed", "--home", str(h), "--max-blob-bytes", str(LIMIT)])
    cap = capsys.readouterr()
    assert rc == 1 and "verification FAILED" in cap.err and "tree differs" in cap.err, cap.out + cap.err
    kept = kept_refs(h)
    assert len(kept) == 1 and out(h, "rev-parse", kept[0]) == s["D"] and kept[0] in cap.err
    assert out(h, "rev-parse", "HEAD") != s["D"]  # not moved back


# ── 9: the #4205 rewrite guard stays intact ──────────────────────────────────────────────────────────
def test_9_with_the_rewrite_guard_installed_the_squash_passes_and_a_pushed_rewrite_still_refuses(tmp_path, monkeypatch):
    import engram_core
    monkeypatch.delenv("ENGRAM_ALLOW_HISTORY_REWRITE", raising=False)
    h, _, s = make_seat(tmp_path)
    monkeypatch.setattr(engram_core, "DATA_DIR", h)
    assert engram_core._install_rewrite_guard() == "installed"
    assert (h / ".git" / "hooks" / "reference-transaction").exists()
    r = squash(h)
    assert r.returncode == 0, r.stdout + r.stderr
    assert out(h, "rev-parse", "HEAD^") == s["A"]
    assert not (h / "backup-rewrite.log").exists()  # the guard's override was never used
    git(h, "push", "-q", "origin", "HEAD")
    pushed = out(h, "rev-parse", "HEAD")
    # hand-made: squash INTO a pushed commit (replace it by a commit on its parent) must still refuse
    forged = out(h, "commit-tree", f"{pushed}^{{tree}}", "-m", "forged")
    rr = git(h, "update-ref", "refs/heads/master", forged, pushed, check=False)
    assert rr.returncode != 0 and "refusing to rewrite pushed commit" in rr.stderr
    assert out(h, "rev-parse", "HEAD") == pushed


# ── 10: --repair is not blocked by the kept ref ──────────────────────────────────────────────────────
def test_10_repair_after_a_squash_ignores_the_kept_refs_oversize_blob(tmp_path):
    h, bare, s = make_seat(tmp_path)
    assert squash(h).returncode == 0
    assert oversize_in_history(h, ["--all"]), "the kept ref must hold the oversize blob"
    r = run(h, "--repair", "--max-blob-bytes", str(LIMIT))
    assert r.returncode == 0, r.stdout + r.stderr
    assert out(bare, "rev-parse", "master") == out(h, "rev-parse", "HEAD")


def test_10_repair_still_refuses_an_oversize_blob_in_a_real_branch(tmp_path):
    h, _, _ = make_seat(tmp_path)
    r = run(h, "--repair", "--max-blob-bytes", str(LIMIT))
    assert r.returncode == 4, r.stdout + r.stderr


# ── 11: stage_split_dump's refusal reason (PR 5031 nit) ──────────────────────────────────────────────
def _split_repo(tmp_path, *, tracked):
    h = tmp_path / "sp"
    h.mkdir()
    git(h, "init", "-q", "-b", "master")
    git(h, "config", "user.email", "t@example.invalid")
    git(h, "config", "user.name", "t")
    git(h, "config", "commit.gpgsign", "false")
    (h / "config.json").write_text("{}\n")
    (h / "knowledge.sql").write_text("BEGIN TRANSACTION;\nCREATE TABLE t(a);\nINSERT INTO t VALUES(1);\nCOMMIT;\n")
    git(h, "add", "config.json", "knowledge.sql")
    git(h, "commit", "-q", "-m", "old layout")
    if not tracked:
        git(h, "rm", "--cached", "-q", "knowledge.sql")
        git(h, "commit", "-q", "-m", "after the transition")
    return h


def _runner(h):
    def g(*args):
        return subprocess.run(["git", *args], cwd=h, capture_output=True, text=True)
    return g


def test_11_a_manifestless_split_says_left_tracked_only_while_knowledge_sql_is_tracked(tmp_path):
    import engram_snapshot_worker as w
    h = _split_repo(tmp_path, tracked=True)
    (h / "knowledge.sql.d").mkdir()
    (h / "knowledge.sql.d" / "0000-head.sql").write_text("BEGIN TRANSACTION;\n")
    r = w.stage_split_dump(_runner(h), h, ["config.json"])
    assert r["ok"] is False and r["reason"].endswith("knowledge.sql left tracked"), r

    h2 = _split_repo(tmp_path / "u", tracked=False) if (tmp_path / "u").mkdir() is None else None
    (h2 / "knowledge.sql.d").mkdir()
    (h2 / "knowledge.sql.d" / "0000-head.sql").write_text("BEGIN TRANSACTION;\n")
    r = w.stage_split_dump(_runner(h2), h2, ["config.json"])
    assert r["ok"] is False and "MANIFEST" in r["reason"], r
    assert "left tracked" not in r["reason"]
    assert r["reason"].endswith("the previous commit's split stays in place"), r


def test_11_the_ignored_parts_refusal_follows_the_same_rule(tmp_path):
    import engram_backup
    import engram_snapshot_worker as w
    for tracked in (True, False):
        base = tmp_path / ("t" if tracked else "f")
        base.mkdir()
        h = _split_repo(base, tracked=tracked)
        engram_backup.split_dump(str(h / "knowledge.sql"), str(h / "knowledge.sql.d"))
        (h / ".gitignore").write_text("*.sql\n")
        git(h, "add", "-f", ".gitignore")
        git(h, "commit", "-q", "-m", "user ignores sql files")
        r = w.stage_split_dump(_runner(h), h, ["config.json"])
        assert r["ok"] is False and "ignore" in r["reason"], r
        if tracked:
            assert r["reason"].endswith("knowledge.sql left tracked"), r
        else:
            assert "left tracked" not in r["reason"] and r["reason"].endswith("the previous commit's split stays in place"), r
