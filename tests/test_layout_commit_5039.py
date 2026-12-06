"""#5039 (part of #5017): the split transition is a layout-only commit, then the content commit.

Before: the first backup commit on a seat whose HEAD tracks the single ``knowledge.sql`` untracked it, added
``knowledge.sql.d/`` and cut those parts from the FRESH dump, so one commit carried the layout change and that
day's content. Now the layout change is its own commit, cut from the dump AS COMMITTED at HEAD; the ordinary
commit follows, cut from the fresh dump.

Real tmp repos and real dumps. The only fakes are wrappers around the real ``_git`` that make ONE subcommand fail
(or race), to prove a failure leaves the single layout tracked. Cells (the numbers follow the issue's Contract):

  0   read_committed_dump("HEAD") on a single-file HEAD returns that blob's bytes
  1   single-file HEAD: exactly two commits; already split: exactly one (worker and sync paths)
  2   after commit 1: knowledge.sql untracked, join(parts) == knowledge.sql at its parent byte for byte, only
      .gitignore / knowledge.sql / knowledge.sql.d/* differ, the message carries the sha256 and length
  3   fresh dump equal to the committed one: commit 1 and no commit 2 (a commit the caller reports and pushes)
  4   a failure making commit 1 (hash-object, mktree, commit-tree, a refused swap, an ignore rule on the parts):
      single layout still tracked, failure reported, no one-commit transition, nothing half done; a retry works
  6   --squash-unpushed on a single-file upstream: layout commit L on the upstream, then the squash commit
  6b  --squash-unpushed when the upstream is already split: unchanged (one commit)
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_split_commit_5017b import (  # noqa: F401  (fixtures are imported so this module can use them)
    GIT_ENV, _stub_embedder, add_nodes, head, home, local_dump, nap, run_sync, sh, small_cap, sync_env, tree,
)
from test_squash_unpushed_5017c import KEPT_NS, git, kept_refs, out as gout, run, snapshot

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.append(_SRC_ENGRAM)

import engram_backup  # noqa: E402
import engram_core  # noqa: E402

SUBJECT = "backup: split knowledge.sql into knowledge.sql.d (layout only, content unchanged)"
LAYOUT_PATHS_OK = (".gitignore", "knowledge.sql")


def blob_bytes(repo, rev, path):
    r = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{rev}:{path}"], capture_output=True, env=GIT_ENV)
    assert r.returncode == 0, r.stderr
    return r.stdout


def commits_since(repo, base):
    """Subjects of the commits on HEAD after ``base``, oldest first."""
    return sh(repo, "log", "--reverse", "--format=%s", f"{base}..HEAD").splitlines()


def changed_paths(repo, a, b):
    return sh(repo, "diff-tree", "-r", "--no-renames", "--name-only", a, b).splitlines()


def assert_layout_only(repo, parent, commit):
    names = changed_paths(repo, parent, commit)
    stray = [n for n in names if n not in LAYOUT_PATHS_OK and not n.startswith("knowledge.sql.d/")]
    assert not stray, f"layout commit touched {stray}"
    assert "knowledge.sql" in names and "knowledge.sql.d/MANIFEST.json" in names, names
    assert "knowledge.sql" not in sh(repo, "ls-tree", "-r", "--name-only", commit).splitlines()


class Seat:
    """One commit path (worker or sync) on a repo whose HEAD tracks the single knowledge.sql."""

    def __init__(self, kind, home_dir, conn=None):
        self.kind, self.home, self.conn, self.n = kind, home_dir, conn, 0

    def change(self):
        """A real content change to the graph, so the fresh dump differs from the committed one."""
        self.n += 1
        if self.kind == "worker":
            add_nodes(self.home, 3, start=100 * self.n)
        else:
            for i in range(3):
                self.conn.execute("INSERT INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', ?, 't')",
                                  (f"ob_8{self.n}{i:03d}", f"changed {self.n} {i} " + "z" * 200))
            self.conn.commit()

    def run(self, **kw):
        return nap(self.home, **kw) if self.kind == "worker" else run_sync(self.conn)

    def commit_prep(self):
        """Commit graph_snapshot.md (and anything else untracked) so the only change a run can see is the dump."""
        (self.home / "graph_snapshot.md").write_text("# snapshot\n")
        sh(self.home, "add", "graph_snapshot.md")
        sh(self.home, "commit", "-q", "-m", "prep")

    def patch_git(self, monkeypatch, wrapper_factory):
        real = engram_core._git
        monkeypatch.setattr(engram_core, "_git", wrapper_factory(real))
        return real


@pytest.fixture(params=["worker", "sync"])
def seat(request, small_cap):
    if request.param == "worker":
        h = request.getfixturevalue("home")
        return Seat("worker", h)
    h, conn = request.getfixturevalue("sync_env")
    return Seat("sync", h, conn)


# ------------------------------------------------------------------ 0: Step 0, the committed bytes

def test_0_read_committed_dump_on_a_single_file_head_returns_the_blob_bytes(home):
    want = blob_bytes(home, "HEAD", "knowledge.sql")
    assert "knowledge.sql.d/MANIFEST.json" not in tree(home)
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(home)) == want


# ------------------------------------------------------------------ 1: two commits, then one

def test_1_a_single_file_head_gets_exactly_two_commits_and_a_split_head_exactly_one(seat):
    base = head(seat.home)
    seat.change()
    r = seat.run()
    assert r["git_committed"] is True, r
    subjects = commits_since(seat.home, base)
    assert len(subjects) == 2, subjects
    assert subjects[0] == SUBJECT
    assert subjects[1].startswith("[") and "layout" not in subjects[1], subjects
    assert r["commit_sha"] == head(seat.home)
    assert r["layout_commit_sha"] == sh(seat.home, "rev-parse", "HEAD~1")
    mid = head(seat.home)
    seat.change()
    r2 = seat.run()
    assert r2["git_committed"] is True, r2
    assert len(commits_since(seat.home, mid)) == 1, "no layout commit ever again"
    assert "layout_commit_sha" not in r2
    assert SUBJECT not in commits_since(seat.home, base)[2:]


# ------------------------------------------------------------------ 2: byte-equal and layout-only

def test_2_commit_1_joins_to_the_parent_dump_byte_for_byte_and_changes_only_the_layout(seat):
    base = head(seat.home)
    committed_single = blob_bytes(seat.home, base, "knowledge.sql")
    seat.change()
    assert seat.run()["git_committed"] is True
    c2 = head(seat.home)
    c1 = sh(seat.home, "rev-parse", "HEAD~1")
    assert sh(seat.home, "rev-parse", "HEAD~2") == base
    assert engram_backup.read_committed_dump(c1, repo_dir=str(seat.home)) == committed_single
    assert_layout_only(seat.home, base, c1)
    # the content change is commit 2's, and it is per part
    assert engram_backup.read_committed_dump(c2, repo_dir=str(seat.home)) == local_dump(seat.home)
    assert local_dump(seat.home) != committed_single
    assert [n for n in changed_paths(seat.home, c1, c2) if n.startswith("knowledge.sql.d/")]
    assert "knowledge.sql" not in changed_paths(seat.home, c1, c2)
    # the message lets anyone check that this commit changes no content
    msg = sh(seat.home, "log", "-1", "--format=%B", c1)
    assert msg.splitlines()[0] == SUBJECT
    assert hashlib.sha256(committed_single).hexdigest() in msg
    assert f"{len(committed_single)} bytes" in msg
    assert sh(seat.home, "status", "--porcelain") == ""
    # .gitignore at commit 1 is the parent's plus the one line
    parent_gi = blob_bytes(seat.home, base, ".gitignore").decode().splitlines()
    c1_gi = blob_bytes(seat.home, c1, ".gitignore").decode().splitlines()
    assert c1_gi == parent_gi + ["/knowledge.sql"]


def test_2b_commit_1_takes_gitignore_from_head_not_from_the_working_tree(seat):
    base = head(seat.home)
    gi = seat.home / ".gitignore"
    gi.write_text(gi.read_text() + "# an uncommitted local edit\n")
    seat.change()
    assert seat.run()["git_committed"] is True
    c1 = sh(seat.home, "rev-parse", "HEAD~1")
    assert "uncommitted local edit" not in blob_bytes(seat.home, c1, ".gitignore").decode()
    assert blob_bytes(seat.home, c1, ".gitignore").decode().splitlines() == \
        blob_bytes(seat.home, base, ".gitignore").decode().splitlines() + ["/knowledge.sql"]
    assert_layout_only(seat.home, base, c1)


# ------------------------------------------------------------------ 3: nothing else to commit

def test_3_a_fresh_dump_equal_to_the_committed_one_gives_commit_1_and_no_commit_2(seat):
    seat.commit_prep()
    base = head(seat.home)
    r = seat.run(captured_at="2026-06-01T00:00:00.000000Z") if seat.kind == "worker" else seat.run()
    assert r["git_committed"] is True, r
    assert commits_since(seat.home, base) == [SUBJECT]
    assert r["commit_sha"] == head(seat.home) == r["layout_commit_sha"]
    assert r["remote_push"] if seat.kind == "sync" else True
    assert_layout_only(seat.home, base, head(seat.home))
    assert sh(seat.home, "status", "--porcelain") == ""
    # and the next run, still nothing new: no commit at all
    again = seat.run(captured_at="2026-06-02T00:00:00.000000Z") if seat.kind == "worker" else seat.run()
    assert again["git_committed"] is False and again["reason"] == "no changes since last commit"


# ------------------------------------------------------------------ 4: failures

def failing(subcmd, err="injected failure"):
    def factory(real):
        def g(*a, **k):
            if a and a[0] == subcmd:
                r = subprocess.CompletedProcess([engram_core.GIT_EXE, *a], 1)
                r.stdout, r.stderr = "", err
                return r
            return real(*a, **k)
        return g
    return factory


def refused_swap(seat_home):
    """The real update-ref, after another writer moved HEAD: the compare-and-swap refuses."""
    moved = {}

    def factory(real):
        def g(*a, **k):
            if a and a[0] == "update-ref" and "HEAD" in a:
                sha = sh(seat_home, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "interloper")
                sh(seat_home, "update-ref", "HEAD", sha)
                moved["sha"] = sha
            return real(*a, **k)
        return g
    return factory, moved


def reachable_with_parts(repo):
    """Every commit reachable from any ref whose tree holds a split manifest."""
    shas = sh(repo, "rev-list", "--all").splitlines()
    return [s for s in shas if "knowledge.sql.d/MANIFEST.json" in sh(repo, "ls-tree", "-r", "--name-only", s).splitlines()]


def assert_nothing_half_done(seat, before):
    assert head(seat.home) == before["head"] or "interloper" in sh(seat.home, "log", "-1", "--format=%s")
    assert sh(seat.home, "ls-files") == before["index"], "the index is as it was"
    assert "knowledge.sql" in sh(seat.home, "ls-files").splitlines()
    assert (seat.home / ".gitignore").read_bytes() == before["gitignore"]
    assert reachable_with_parts(seat.home) == [], "no commit may hold the split layout"
    assert "knowledge.sql" in sh(seat.home, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def state(seat):
    return {"head": head(seat.home), "index": sh(seat.home, "ls-files"),
            "gitignore": (seat.home / ".gitignore").read_bytes()}


@pytest.mark.parametrize("subcmd", ["hash-object", "mktree", "commit-tree"])
def test_4_a_failure_building_commit_1_leaves_the_single_layout_and_makes_no_one_commit_transition(
        seat, monkeypatch, subcmd):
    seat.change()
    before = state(seat)
    real = seat.patch_git(monkeypatch, failing(subcmd))
    r = seat.run()
    assert r["git_committed"] is False, r
    assert r["reason"].startswith("layout commit failed") and subcmd in r["reason"], r
    assert_nothing_half_done(seat, before)
    # the control: once git answers, the same run makes the two commits
    monkeypatch.setattr(engram_core, "_git", real)
    ok = seat.run()
    assert ok["git_committed"] is True, ok
    assert len(commits_since(seat.home, before["head"])) == 2


def test_4b_a_refused_swap_is_reported_and_the_moved_head_is_not_overwritten(seat, monkeypatch):
    seat.change()
    before = state(seat)
    factory, moved = refused_swap(seat.home)
    seat.patch_git(monkeypatch, factory)
    r = seat.run()
    assert r["git_committed"] is False, r
    assert r["reason"].startswith("layout commit failed"), r
    assert moved and head(seat.home) == moved["sha"], "the interloper's commit still stands"
    assert sh(seat.home, "ls-files") == before["index"]
    assert reachable_with_parts(seat.home) == []
    assert "knowledge.sql" in sh(seat.home, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def test_4c_an_ignore_rule_that_matches_the_parts_refuses_before_any_commit(seat):
    gi = seat.home / ".gitignore"
    gi.write_text(gi.read_text() + "*.sql\n")
    sh(seat.home, "add", ".gitignore")
    sh(seat.home, "commit", "-q", "-m", "user ignores sql files")
    seat.change()
    before = state(seat)
    r = seat.run()
    assert r["git_committed"] is False, r
    assert r["reason"].startswith("layout commit") and "ignore" in r["reason"], r
    assert_nothing_half_done(seat, before)


def test_4d_a_dump_that_cannot_be_split_is_a_reported_failure_not_a_one_commit_transition(seat, monkeypatch):
    # the COMMITTED dump is what commit 1 splits; make that one unsplittable (a NUL byte)
    seat.change()
    before = state(seat)
    real_split = engram_backup.split_dump
    calls = []

    def split(src, out_dir, *a, **k):
        calls.append(src)
        if len(calls) == 2:  # the first call is the fresh dump's own split, the second is commit 1's
            raise engram_backup.DumpSplitError("injected: committed dump cannot be split")
        return real_split(src, out_dir, *a, **k)

    monkeypatch.setattr(engram_backup, "split_dump", split)
    r = seat.run()
    assert len(calls) >= 2, calls
    assert r["git_committed"] is False and r["reason"].startswith("layout commit failed"), r
    assert "cannot be split" in r["reason"], r
    assert_nothing_half_done(seat, before)
    # no leftover temp directory under the pending dir
    pending = seat.home / "db-backup" / ".pending"
    assert not pending.is_dir() or not [p for p in pending.iterdir() if p.name.startswith("layout")]


def test_4e_parts_that_join_cleanly_to_other_bytes_fail_the_read_back_before_head_moves(seat, monkeypatch):
    # commit 1's split runs on bytes one line longer than the committed dump: the parts and manifest agree with
    # each other, so the join's own checks pass, and only the builder's comparison with the parent's file can see it
    seat.change()
    before = state(seat)
    real_split = engram_backup.split_dump
    calls = []

    def split(src, out_dir, *a, **k):
        calls.append(src)
        if len(calls) == 2:
            Path(src).write_bytes(Path(src).read_bytes() + b"SELECT 1;\n")
        return real_split(src, out_dir, *a, **k)

    monkeypatch.setattr(engram_backup, "split_dump", split)
    r = seat.run()
    assert len(calls) >= 2, calls
    assert r["git_committed"] is False and r["reason"].startswith("layout commit failed"), r
    assert "verification failed" in r["reason"], r
    assert_nothing_half_done(seat, before)



def test_4f_a_content_commit_that_fails_after_the_layout_commit_reports_the_layout_sha(seat, monkeypatch):
    # commit 1 lands, then the ordinary commit fails: HEAD has moved, and the report must say to where
    seat.change()
    before = state(seat)
    real = seat.patch_git(monkeypatch, failing("commit"))
    r = seat.run()
    assert r["git_committed"] is False and r["reason"].startswith("git commit failed"), r
    layout = r.get("layout_commit_sha")
    assert layout and head(seat.home) == layout, r
    assert sh(seat.home, "log", "-1", "--format=%s", layout) == SUBJECT
    assert_layout_only(seat.home, before["head"], layout)
    # the control: once git answers, the next run carries the content on top of it, one commit
    monkeypatch.setattr(engram_core, "_git", real)
    ok = seat.run()
    assert ok["git_committed"] is True, ok
    assert len(commits_since(seat.home, layout)) == 1



def fail_post_swap_reset(real):
    def g(*a, **k):
        if a and a[0] == "reset" and ".gitignore" in a:
            r = subprocess.CompletedProcess([engram_core.GIT_EXE, *a], 1)
            r.stdout, r.stderr = "", "fatal: Unable to create index.lock: File exists (injected)"
            return r
        return real(*a, **k)
    return g


def test_4h_a_failed_index_sync_after_the_swap_is_healed_by_the_next_run(seat, monkeypatch):
    # Borges's probe on PR 5045: the swap lands, the index-only reset fails (a held index.lock), and the next run
    # must not wedge on `git rm --cached knowledge.sql`
    seat.change()
    before = state(seat)
    real = seat.patch_git(monkeypatch, fail_post_swap_reset)
    first = seat.run()
    assert first["git_committed"] is False, first
    layout = head(seat.home)
    assert layout != before["head"] and sh(seat.home, "log", "-1", "--format=%s") == SUBJECT
    assert "knowledge.sql" in sh(seat.home, "ls-files").splitlines(), "the reset failed, so the index is stale"
    monkeypatch.setattr(engram_core, "_git", real)
    second = seat.run()
    assert second["git_committed"] is True, second
    assert commits_since(seat.home, layout) and len(commits_since(seat.home, layout)) == 1
    assert "knowledge.sql" not in sh(seat.home, "ls-files").splitlines()
    assert "/knowledge.sql" in blob_bytes(seat.home, "HEAD", ".gitignore").decode().splitlines()
    assert "knowledge.sql" not in sh(seat.home, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def test_4i_the_heal_leaves_an_unborn_or_unsplit_head_alone(tmp_path):
    import engram_snapshot_worker as sw
    h = tmp_path / "r"
    h.mkdir()
    sh(h, "init", "-q", "-b", "master")
    (h / "knowledge.sql").write_text("SELECT 1;\n")
    sh(h, "add", "knowledge.sql")  # no HEAD yet, the index tracks the single file: not a layout commit's state
    calls = []

    def git(*a, **k):
        calls.append(a[0])
        return subprocess.run(["git", "-C", str(h), *a], capture_output=True, text=True, env=GIT_ENV)
    assert sw._heal_index_after_layout_commit(git) == ""
    assert "reset" not in calls
    assert sh(h, "ls-files") == "knowledge.sql"
    # a HEAD that is not split (here it holds neither layout) with knowledge.sql staged: also not that state
    sh(h, "rm", "--cached", "-q", "knowledge.sql")
    (h / "config.json").write_text("{}\n")
    sh(h, "add", "config.json")
    sh(h, "commit", "-q", "-m", "first")
    sh(h, "add", "knowledge.sql")
    calls.clear()
    assert sw._heal_index_after_layout_commit(git) == ""
    assert "reset" not in calls
    assert "knowledge.sql" in sh(h, "ls-files").splitlines()

def test_4g_the_layout_step_git_failure_is_classified_by_the_add_rules_and_nothing_wider(tmp_path, monkeypatch):
    import engram_snapshot_worker as sw
    monkeypatch.setattr(engram_core, "DATA_DIR", tmp_path)
    pfx = "layout commit failed: git ls-tree HEAD failed: "
    no_repo = "fatal: not a git repository (or any of the parent directories): .git"
    no_git = f"[Errno 2] No such file or directory: {engram_core.GIT_EXE!r}"
    assert sw._is_benign_no_commit(pfx + no_repo) is True  # S1: no repository at all
    assert sw._is_benign_no_commit(pfx + no_git) is True  # S2: no git binary
    (tmp_path / ".git").mkdir()
    assert sw._is_benign_no_commit(pfx + no_repo) is False  # a damaged repository stays pending
    assert sw._is_benign_no_commit(pfx + "fatal: bad object HEAD") is False
    # only that one prefix is mapped: the same text after any other layout step is not benign
    assert sw._is_benign_no_commit("layout commit failed: " + no_repo) is False
    assert sw._is_benign_no_commit("layout commit failed: git rev-parse HEAD failed: " + no_repo) is False

# ------------------------------------------------------------------ 6: --squash-unpushed

LIMIT = 4000  # a MANIFEST.json of a many-part split is over 1 kB; the squash tool's own limit is set per run


def squash(home, *extra, **kw):
    return run(home, "--squash-unpushed", "--max-blob-bytes", str(LIMIT), *extra, **kw)


D1 = ('BEGIN TRANSACTION;\nCREATE TABLE "alpha" (x TEXT);\nINSERT INTO "alpha" VALUES(\'one\');\n'
      'CREATE TABLE "beta" (x TEXT);\nINSERT INTO "beta" VALUES(\'two\');\nINSERT INTO "beta" VALUES(\'three\');\n'
      'CREATE INDEX "i_beta" ON "beta" (x);\nCOMMIT;\n').encode()
D2 = D1.replace(b"'two'", b"'two-changed-" + b"y" * 150 + b"'")
D3 = D2.replace(b"'one'", b"'one-changed-" + b"w" * 150 + b"'")


def put_split(h, dump_bytes, cap=200, first=False):
    """Replace the working-tree knowledge.sql.d with the split of ``dump_bytes`` and stage it."""
    (h / "knowledge.sql").write_bytes(dump_bytes)
    engram_backup.split_dump(str(h / "knowledge.sql"), str(h / "knowledge.sql.d"), cap_bytes=cap)
    git(h, "add", "-A", "--", "knowledge.sql.d")
    if first:
        (h / ".gitignore").write_text((h / ".gitignore").read_text() + "/knowledge.sql\n")
        git(h, "add", ".gitignore")
        git(h, "rm", "--cached", "-q", "--ignore-unmatch", "--", "knowledge.sql")


def make_layout_seat(tmp_path, up_layout="single", invalid_upstream_dump=False):
    """A tmp home with a bare origin. Pushed A holds the dump (single file or split). Local B (an oversize blob +
    the split layout of D2) and C (blob gone, D3) are unpushed; HEAD = C, which holds the split layout."""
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
    (h / ".gitignore").write_text("db-backup/\n")
    git(h, "add", ".gitignore")
    if up_layout == "single":
        (h / "knowledge.sql").write_bytes(b"\xff\xfe not utf-8\n" if invalid_upstream_dump else D1)
        git(h, "add", "knowledge.sql")
    else:
        put_split(h, D1, first=True)
    git(h, "commit", "-q", "-m", "A")
    git(h, "push", "-q", "-u", "origin", "master")
    shas = {"A": gout(h, "rev-parse", "HEAD")}
    (h / "big.bin").write_text("x" * (LIMIT + 2000))
    git(h, "add", "big.bin")
    put_split(h, D2, first=(up_layout == "single"))
    git(h, "commit", "-q", "-m", "B")
    shas["B"] = gout(h, "rev-parse", "HEAD")
    git(h, "rm", "-q", "big.bin")
    put_split(h, D3)
    git(h, "commit", "-q", "-m", "C")
    shas["C"] = gout(h, "rev-parse", "HEAD")
    return h, shas


def test_6_squash_on_a_single_file_upstream_makes_a_layout_commit_then_the_squash_commit(tmp_path):
    h, shas = make_layout_seat(tmp_path)
    old_tree = gout(h, "rev-parse", f"{shas['C']}^{{tree}}")
    r = squash(h)
    assert r.returncode == 0, (r.stdout, r.stderr)
    new = gout(h, "rev-parse", "HEAD")
    layout = gout(h, "rev-parse", "HEAD^")
    assert gout(h, "rev-list", "--count", f"{shas['A']}..HEAD") == "2"
    assert gout(h, "rev-parse", f"{layout}^") == shas["A"]
    assert gout(h, "rev-parse", f"{new}^{{tree}}") == old_tree, "the squashed content is OLD's tree"
    assert gout(h, "log", "-1", "--format=%s", layout) == SUBJECT
    # L: byte-equal to the pushed single file, layout-only against it
    assert engram_backup.read_committed_dump(layout, repo_dir=str(h)) == D1
    assert_layout_only(h, shas["A"], layout)
    msg = gout(h, "log", "-1", "--format=%B", layout)
    assert hashlib.sha256(D1).hexdigest() in msg and f"{len(D1)} bytes" in msg
    # the kept ref still holds the old tip; no oversize blob is left in what is pushed
    assert len(kept_refs(h)) == 1 and gout(h, "rev-parse", kept_refs(h)[0]) == shas["C"]
    assert str(new) in r.stdout and str(layout) in r.stdout, r.stdout


def test_6a_dry_run_names_both_commits_and_changes_nothing(tmp_path):
    h, shas = make_layout_seat(tmp_path)
    before = snapshot(h)
    r = squash(h, "--dry-run")
    assert r.returncode == 0, (r.stdout, r.stderr)
    text = r.stdout
    assert "layout-only" in text and "then squash" in text, text
    assert text.index("layout-only") < text.index("then squash"), "the layout commit comes first"
    assert shas["A"][:8] in text
    assert snapshot(h) == before and kept_refs(h) == []


def test_6b_an_already_split_upstream_keeps_the_one_commit_squash(tmp_path):
    h, shas = make_layout_seat(tmp_path, up_layout="split")
    r = squash(h)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert gout(h, "rev-list", "--count", f"{shas['A']}..HEAD") == "1"
    assert SUBJECT not in gout(h, "log", "--format=%s", f"{shas['A']}..HEAD")
    (tmp_path / "again").mkdir()
    dry = squash(make_layout_seat(tmp_path / "again", up_layout="split")[0], "--dry-run")
    assert "layout-only" not in dry.stdout


def test_6c_a_layout_commit_that_cannot_be_made_stops_before_anything_moves(tmp_path):
    h, shas = make_layout_seat(tmp_path, invalid_upstream_dump=True)
    before = snapshot(h)
    r = squash(h)
    assert r.returncode != 0, (r.stdout, r.stderr)
    assert "layout" in r.stderr, r.stderr
    assert snapshot(h) == before, "no half transition: refs, HEAD, index unchanged"
    assert kept_refs(h) == []
    assert gout(h, "rev-list", "--count", f"{shas['A']}..HEAD") == "2", "never a one-commit squash instead"


def test_6d_a_failed_read_of_the_tip_refuses_instead_of_a_one_commit_squash(tmp_path):
    # the tip's manifest read fails (a git on PATH that refuses that one ls-tree): the tool must refuse, not
    # decide "the tip is not split" and squash in one commit
    h, shas = make_layout_seat(tmp_path)
    old = gout(h, "rev-parse", "HEAD")
    real_git = subprocess.run(["sh", "-c", "command -v git"], capture_output=True, text=True).stdout.strip()
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = ls-tree ] && [ "$2" = --name-only ] && [ "$3" = {old} ]; then\n'
        '  echo "fatal: injected read failure" >&2; exit 128\n'
        "fi\n"
        f'exec "{real_git}" "$@"\n')
    (fake / "git").chmod(0o755)
    before = snapshot(h)
    r = squash(h, env_extra={"PATH": f"{fake}{os.pathsep}{os.environ.get('PATH', '')}"})
    assert r.returncode != 0, (r.stdout, r.stderr)
    assert "injected read failure" in r.stderr, r.stderr
    assert snapshot(h) == before, "nothing moved"
    assert kept_refs(h) == []
    assert gout(h, "rev-list", "--count", f"{shas['A']}..HEAD") == "2", "never a one-commit squash instead"
