"""#5017 part B: both commit paths commit the dump as parts, and the git-history readers join either layout.

Real temp git repos and real dumps; no git mocks. Part A (tests/test_dump_split_5017.py) covers split / join /
read_committed_dump themselves; here the claim is that the NAP paths use them:

  1  worker path, first nap after upgrade on a repo whose HEAD tracks knowledge.sql: parts + MANIFEST committed,
     no knowledge.sql in the tree, `/knowledge.sql` in .gitignore, read_committed_dump(HEAD) == the local file
  2  the same for the sync _commit_snapshot_sync path
  3  second nap, marker-only change: no commit
  4  a table shrinks below the cap: the continuation part leaves the tree in the next commit
  5  DumpSplitError: the job fails loudly, nothing committed, old parts untouched (worker and sync)
  6  restore_drill --from-git on a split-layout HEAD (and on an old-layout one)
  7  health.series over old, transition and split commits
  9  restore_drill dump-time bound (B9) for a marker-less dump
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from test_restore_drill_4647 import (  # noqa: F401  (rd is the loaded restore_drill module)
    drill, live_exec, make_home, rd, stub_embed, strip_marker,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.append(_SRC_ENGRAM)

import engram_backup  # noqa: E402
import engram_core  # noqa: E402
import engram_snapshot_worker as w  # noqa: E402

_REAL_SPLIT = engram_backup.split_dump  # before any test patches it

GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
IGNORES = "*.db\n*.lockdir/\n*.db-*\ndb-backup/\nbackup-push-status.json\nworker-state.json\n__pycache__/\n"
SMALL_CAP = 4000


@pytest.fixture(autouse=True)
def _stub_embedder(monkeypatch):
    monkeypatch.setattr(rd, "_embed_texts", stub_embed)


def sh(cwd, *args, check=True):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV)
    if check:
        assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout.strip() if check else r


def git_init(cwd):
    """A repo with its own identity: the product commit paths run git with the inherited environment, not GIT_ENV,
    and conftest hides the global config, so without a local identity they only commit where git can fall back on
    the account name (#5041)."""
    sh(cwd, "init", "-q", "-b", "master")
    sh(cwd, "config", "user.name", "t")
    sh(cwd, "config", "user.email", "t@example.invalid")


def tree(home, rev="HEAD"):
    return sorted(sh(home, "ls-tree", "-r", "--name-only", rev).splitlines())


def head(home):
    return sh(home, "rev-parse", "HEAD")


def init_old_layout(home, ignores=None):
    """The state of an install before this change: HEAD tracks knowledge.sql (and not the .d directory)."""
    git_init(home)
    (home / ".gitignore").write_text(IGNORES if ignores is None else ignores)
    (home / "config.json").write_text("{}\n")
    sh(home, "add", ".gitignore", "config.json", "knowledge.sql")
    sh(home, "commit", "-q", "-m", "old layout")


@pytest.fixture
def small_cap(monkeypatch):
    """Both commit paths call split_dump(sql, dir) with the default cap; run them with a small one."""
    orig = engram_backup.split_dump

    def capped(sql_path, out_dir, cap_bytes=SMALL_CAP):
        return orig(sql_path, out_dir, cap_bytes=cap_bytes)

    monkeypatch.setattr(engram_backup, "split_dump", capped)
    return orig


def add_nodes(home, n, start=0, size=300):
    conn = sqlite3.connect(home / "knowledge.db")
    for i in range(start, start + n):
        conn.execute(
            "INSERT INTO nodes(id,type,claim,created_at,is_current,status,confidence,recall_count) "
            "VALUES(?,?,?,?,1,'active',0.85,0)",
            (f"ob_9{i:03d}", "observation", f"bulk {i} " + "x" * size, "2026-01-01T00:00:00Z"))
    conn.commit()
    conn.close()


@pytest.fixture
def home(tmp_path, monkeypatch, small_cap):
    h = make_home(tmp_path)
    monkeypatch.setattr(engram_core, "DATA_DIR", h)
    monkeypatch.setattr(w, "_data_dir", lambda: h)
    # graph_snapshot.md carries a "Generated:" time, so every real nap changes it; pin it to test the dump alone.
    monkeypatch.setattr(engram_core, "_generate_snapshot", lambda conn: "# snapshot\n")
    init_old_layout(h)
    return h


def nap(home, captured_at=None):
    """The worker's two steps for one captured snapshot: regenerate the derived files, then commit."""
    w._regenerate_derived_files(home / "knowledge.db", captured_at=captured_at)
    return w._commit_snapshot_files("nap", "m")


def local_dump(home):
    return (home / "knowledge.sql").read_bytes()


# ---------------------------------------------------------------- 1, 3, 4, 5: the worker path

def test_1_worker_first_nap_commits_parts_and_leaves_the_tree_without_the_single_file(home):
    assert "knowledge.sql" in tree(home)
    r = nap(home)
    assert r["git_committed"] is True, r
    files = tree(home)
    assert "knowledge.sql" not in files
    assert "knowledge.sql.d/MANIFEST.json" in files
    assert [f for f in files if f.startswith("knowledge.sql.d/") and f.endswith(".sql")]
    assert "/knowledge.sql" in (home / ".gitignore").read_text().splitlines()
    # the transition is two commits (#5039): the layout-only one carries .gitignore, the content one follows
    assert ".gitignore" in sh(home, "show", "--name-only", "--format=", "HEAD~1").splitlines()
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(home)) == local_dump(home)
    assert sh(home, "status", "--porcelain") == ""
    assert sh(home, "ls-files", "--", "knowledge.sql") == ""
    assert len([f for f in files if f.endswith(".sql")]) > 1, "the small cap must make this a multi-part dump"


def test_3_second_nap_with_a_marker_only_change_makes_no_commit(home):
    nap(home, captured_at="2026-06-01T00:00:00.000000Z")
    before = head(home)
    before_parts = {n: p.read_bytes() for n, p in ((q.name, q) for q in (home / "knowledge.sql.d").iterdir())}
    r = nap(home, captured_at="2026-06-02T00:00:00.000000Z")
    assert r == {"git_committed": False, "reason": "no changes since last commit", "head_sha": before}
    assert head(home) == before
    assert sh(home, "status", "--porcelain") == ""
    assert {q.name: q.read_bytes() for q in (home / "knowledge.sql.d").iterdir()} == before_parts
    # the local file kept the committed marker line (the OLD time, not the second nap's), as the single file always did
    assert local_dump(home) == engram_backup.read_committed_dump("HEAD", repo_dir=str(home))
    assert b"2026-06-02" not in local_dump(home).split(b"\n", 1)[0]


def test_3b_the_third_nap_after_a_data_change_commits_once_and_the_one_after_does_not(home):
    nap(home)
    add_nodes(home, 3)
    assert nap(home)["git_committed"] is True
    again = nap(home)
    assert again["git_committed"] is False and again["reason"] == "no changes since last commit"


def test_4_a_table_that_shrinks_below_the_cap_loses_its_continuation_part(home):
    add_nodes(home, 60)
    nap(home)
    before = [f for f in tree(home) if f.startswith("knowledge.sql.d/") and f.endswith(".sql")]
    live_exec(home, "DELETE FROM nodes WHERE id LIKE 'ob_9%'")
    r = nap(home)
    assert r["git_committed"] is True, r
    after = [f for f in tree(home) if f.startswith("knowledge.sql.d/") and f.endswith(".sql")]
    assert len(after) < len(before), (before, after)
    on_disk = sorted(p.name for p in (home / "knowledge.sql.d").iterdir() if p.name.endswith(".sql"))
    assert [a.split("/")[-1] for a in after] == on_disk
    assert sh(home, "status", "--porcelain") == ""
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(home)) == local_dump(home)


def test_4b_worker_with_the_split_dir_ignored_keeps_the_old_file_and_does_not_rewrite_gitignore(home):
    # A user ignore rule on knowledge.sql.d is honoured by the worker exactly as by the sync path: the other files
    # still commit, the parts are not staged, and nothing that only belongs to the split layout happens: no
    # /knowledge.sql line in .gitignore, and the single knowledge.sql is NOT untracked (it stays the only backup).
    gi = home / ".gitignore"
    gi.write_text(gi.read_text() + "knowledge.sql.d/\n")
    sh(home, "add", ".gitignore")
    sh(home, "commit", "-q", "-m", "user ignores the split dir")
    gi_before = gi.read_bytes()
    r = nap(home)
    assert r["git_committed"] is True, r
    files = tree(home)
    assert "knowledge.sql" in files
    assert not [f for f in files if f.startswith("knowledge.sql.d/")]
    assert gi.read_bytes() == gi_before
    assert "knowledge.sql.d" not in r.get("files_committed", [])


def test_4c_a_split_dir_without_its_manifest_is_refused_and_the_old_file_stays_tracked(home):
    # A knowledge.sql.d that is not a complete split (no MANIFEST.json: outside damage, a half-copied directory)
    # must never cause the single knowledge.sql to be untracked, or a commit could hold neither layout.
    (home / "knowledge.sql.d").mkdir()
    (home / "knowledge.sql.d" / "0000-head.sql").write_text("BEGIN TRANSACTION;\n")
    gi_before = (home / ".gitignore").read_bytes()
    r = w.stage_split_dump(engram_core._git, home, ["config.json"])
    assert r["ok"] is False and "MANIFEST" in r["reason"], r
    assert sh(home, "ls-files", "--", "knowledge.sql") == "knowledge.sql"
    assert "knowledge.sql.d/0000-head.sql" not in sh(home, "ls-files")
    assert (home / ".gitignore").read_bytes() == gi_before


def test_4d_parts_skipped_by_an_ignore_rule_are_refused_and_nothing_is_left_half_staged(home):
    # `git add -A -- knowledge.sql.d` skips ignored files inside the directory without an error. With a *.sql rule
    # the manifest is staged and no part is; untracking the single file then would commit an unreadable backup.
    # Every part the staged manifest lists must be in the index first; on a refusal the half-staged directory is
    # taken back out of the index, so no later commit can carry a manifest without its parts.
    gi = home / ".gitignore"
    gi.write_text(gi.read_text() + "*.sql\n")
    sh(home, "add", ".gitignore")
    sh(home, "commit", "-q", "-m", "user ignores sql files")
    before = head(home)
    w._regenerate_derived_files(home / "knowledge.db")
    r = w.stage_split_dump(engram_core._git, home, ["config.json"])
    assert r["ok"] is False, r
    assert "0000-" in r["reason"] and "ignore" in r["reason"], r
    assert "knowledge.sql" in sh(home, "ls-files").splitlines()
    assert not [f for f in sh(home, "ls-files").splitlines() if f.startswith("knowledge.sql.d/")]
    assert head(home) == before
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(home)) is not None


def test_4e_the_fix_script_refuses_ignored_parts_before_it_removes_the_old_history(tmp_path):
    from test_fix_git_backup_owner_snapshot_2652 import SCRIPT, make_store, run_script, seed_git
    home, eh = tmp_path / "h", tmp_path / "e"
    home.mkdir()
    eh.mkdir()
    make_store(eh)
    seeded = seed_git(eh)
    # Step 2 keeps an already-complete canonical .gitignore as it is, so a user's extra rule survives into Step 3.
    # (A file without the canonical patterns is rewritten, which drops the rule: no refusal is needed then.)
    (eh / ".gitignore").write_text("\n".join(engram_core.ENGRAM_GITIGNORE_PATTERNS) + "\n*.sql\n")
    r = run_script(SCRIPT, home, eh)
    assert r.returncode != 0, (r.stdout, r.stderr)
    out = r.stdout + r.stderr
    assert "ignore rule" in out and "0000-head.sql" in out and "aborting before step 5" in out, out
    assert sh(eh, "rev-parse", "HEAD") == seeded  # step 5 never ran: the old history is still there


def test_5_a_split_failure_fails_the_job_loudly_commits_nothing_and_leaves_the_old_parts(home, monkeypatch):
    nap(home)
    committed, before_head = tree(home), head(home)
    before_parts = {p.name: p.read_bytes() for p in (home / "knowledge.sql.d").iterdir()}
    add_nodes(home, 3)

    monkeypatch.setattr(engram_backup, "split_dump", lambda src, out: _REAL_SPLIT(src, out, cap_bytes=10))

    with pytest.raises(engram_backup.DumpSplitError):
        w._regenerate_derived_files(home / "knowledge.db")
    assert head(home) == before_head and tree(home) == committed
    assert {p.name: p.read_bytes() for p in (home / "knowledge.sql.d").iterdir()} == before_parts

    # through the job runner: not retired, left pending for a retry, reason names the error
    snap = w._pending_dir() / "snapshot-1-1.db"
    shutil.copy(home / "knowledge.db", snap)
    job = {"turn": 1, "seq": 1, "snapshot": snap.name, "mode": "nap", "message": "m"}
    assert w._process_job(job) is False
    assert "DumpSplitError" in (w._outcome.value["reason"] or "")
    assert w._outcome.value["retired"] is False and snap.exists()
    assert head(home) == before_head



# ---------------------------------------------------------------- 2, 5b: the sync path

@pytest.fixture
def sync_env(tmp_path, monkeypatch, request):
    """The sync _commit_snapshot_sync on a real data dir: the real server schema, a real git repo whose HEAD
    still tracks knowledge.sql."""
    home = tmp_path / "syncHome"
    home.mkdir()
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", "1")
    # every module path global, not DATA_DIR and DB_PATH alone: a test that ran earlier in the process may have
    # pointed SNAPSHOT_PATH and the rest at a home it has since deleted (EngramdOwner.start re-points them)
    prior = engram_core.DATA_DIR
    engram_core._configure_paths(home)
    request.addfinalizer(lambda: engram_core._configure_paths(prior))
    conn = sqlite3.connect(home / "knowledge.db")
    conn.row_factory = sqlite3.Row
    engram_core._run_db_one_time_setup(conn)
    conn.row_factory = None
    for i in range(30):
        conn.execute("INSERT INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', ?, ?)",
                     (f"ob_{i:04d}", f"claim {i} " + "y" * 200, "2026-01-01T00:00:00"))
    conn.commit()
    engram_backup.dump_stripped(str(home / "knowledge.db"), str(home / "knowledge.sql"))
    monkeypatch.setattr(engram_core, "_generate_snapshot", lambda c: "# snapshot\n")
    # a complete canonical .gitignore, as a real home has: the sync path refreshes an incomplete one unstaged
    init_old_layout(home, ignores="\n".join(engram_core.ENGRAM_GITIGNORE_PATTERNS) + "\n")
    conn.row_factory = sqlite3.Row
    return home, conn


def run_sync(conn):
    with mock.patch.object(engram_core, "_push_head_ensuring_upstream",
                           return_value=subprocess.CompletedProcess([], 1, "", "no remote")), \
         mock.patch.object(engram_core, "_maybe_run_daily_git_gc", return_value={"skipped": True}):
        return engram_core._commit_snapshot_sync(conn, "t", "test", skip_checkpoint=True)


def test_2_sync_path_first_nap_commits_parts_and_leaves_the_tree_without_the_single_file(sync_env, small_cap):
    home, conn = sync_env
    r = run_sync(conn)
    assert r["git_committed"] is True, r
    files = tree(home)
    assert "knowledge.sql" not in files and "knowledge.sql.d/MANIFEST.json" in files
    assert "/knowledge.sql" in (home / ".gitignore").read_text().splitlines()
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(home)) == local_dump(home)
    assert sh(home, "status", "--porcelain") == ""
    again = run_sync(conn)
    assert again["git_committed"] is False and again["reason"] == "no changes since last commit"
    assert (home / ".gitignore").read_text().splitlines().count("/knowledge.sql") == 1


def test_5b_sync_path_split_failure_is_reported_commits_no_dump_and_leaves_the_old_parts(sync_env, small_cap,
                                                                                         monkeypatch):
    home, conn = sync_env
    run_sync(conn)
    before_head = head(home)
    before_parts = {p.name: p.read_bytes() for p in (home / "knowledge.sql.d").iterdir()}
    conn.execute("INSERT INTO nodes (id, type, claim, created_at) VALUES ('ob_9999', 'observation', 'new', 't')")
    conn.commit()
    monkeypatch.setattr(engram_backup, "split_dump", lambda s, o: _REAL_SPLIT(s, o, cap_bytes=10))
    r = run_sync(conn)
    assert "DumpSplitError" in r.get("sql_dump_error", "") or "cap" in r.get("sql_dump_error", ""), r
    assert {p.name: p.read_bytes() for p in (home / "knowledge.sql.d").iterdir()} == before_parts
    assert not any(f.startswith("knowledge.sql.d/") for f in
                   sh(home, "diff", "--name-only", before_head, "HEAD").splitlines())


# ---------------------------------------------------------------- 6: restore drill --from-git

def commit_old(home):
    git_init(home)
    (home / ".gitignore").write_text(IGNORES)
    sh(home, "add", ".gitignore", "knowledge.sql")
    sh(home, "commit", "-q", "-m", "old")


def commit_split(home, cap=SMALL_CAP, date=None):
    engram_backup.split_dump(str(home / "knowledge.sql"), str(home / "knowledge.sql.d"), cap_bytes=cap)
    (home / ".gitignore").write_text(IGNORES + "/knowledge.sql\n")
    sh(home, "add", "-A", "--", "knowledge.sql.d")
    sh(home, "add", ".gitignore")
    sh(home, "rm", "--cached", "-q", "--", "knowledge.sql", check=False)
    env = {**GIT_ENV, **({"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else {})}
    subprocess.run(["git", "-C", str(home), "commit", "-q", "-m", "split"], check=True, capture_output=True, env=env)


def test_6_drill_from_git_rebuilds_from_a_split_layout_head(tmp_path):
    h = make_home(tmp_path)
    commit_old(h)
    commit_split(h)
    assert "knowledge.sql" not in tree(h)
    rep = drill(h, tmp_path / "scratch", from_git=True)
    assert rep.exit_code == 0, rep.failures
    assert rep.dump_source["kind"] == "git" and rep.dump_source["path"] == "HEAD:knowledge.sql.d"
    assert rep.dump_source["commit"] == head(h)


def test_6b_drill_from_git_still_works_on_an_old_layout_head(tmp_path):
    h = make_home(tmp_path)
    commit_old(h)
    rep = drill(h, tmp_path / "scratch", from_git=True)
    assert rep.exit_code == 0, rep.failures
    assert rep.dump_source["path"] == "HEAD:knowledge.sql"


def test_6c_a_damaged_part_is_a_refusal_naming_the_part(tmp_path):
    h = make_home(tmp_path)
    commit_old(h)
    commit_split(h)
    part = sorted(p for p in (h / "knowledge.sql.d").iterdir() if p.name.endswith(".sql"))[1]
    part.write_bytes(part.read_bytes() + b"-- tampered\n")
    sh(h, "add", "-A", "--", "knowledge.sql.d")
    sh(h, "commit", "-q", "-m", "damage")
    with pytest.raises(rd.DrillRefused) as e:
        drill(h, tmp_path / "scratch", from_git=True)
    assert part.name in str(e.value)


# ---------------------------------------------------------------- 7: health.series

def test_7_series_walks_old_transition_and_split_commits_once_each(tmp_path):
    from health import series
    h = tmp_path / "hist"
    h.mkdir()
    git_init(h)
    (h / ".gitignore").write_text("*.db\n")
    db = h / "knowledge.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE nodes (id TEXT PRIMARY KEY, claim TEXT, embedding TEXT);")
    conn.commit()
    counts = []

    def add(n):
        conn.execute("INSERT INTO nodes VALUES (?, ?, NULL)", (f"n{len(counts)}_{n}", "c" * 200))
        conn.commit()

    def commit(msg, date):
        env = {**GIT_ENV, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
        subprocess.run(["git", "-C", str(h), "commit", "-q", "-m", msg], check=True, capture_output=True, env=env)

    def count():
        return conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]

    for i in (1, 2):  # old layout
        add(i)
        engram_backup.dump_stripped(str(db), str(h / "knowledge.sql"))
        sh(h, "add", ".gitignore", "knowledge.sql")
        commit(f"old{i}", f"2026-0{i}-01T00:00:00+00:00")
        counts.append(count())
    add(3)  # the transition: removes knowledge.sql, adds the directory
    engram_backup.dump_stripped(str(db), str(h / "knowledge.sql"))
    engram_backup.split_dump(str(h / "knowledge.sql"), str(h / "knowledge.sql.d"), cap_bytes=600)
    (h / ".gitignore").write_text("*.db\n/knowledge.sql\n")
    sh(h, "add", "-A", "--", "knowledge.sql.d")
    sh(h, "add", ".gitignore")
    sh(h, "rm", "--cached", "-q", "--", "knowledge.sql")
    commit("transition", "2026-03-01T00:00:00+00:00")
    counts.append(count())
    for i in (4, 5):
        add(i)
        engram_backup.dump_stripped(str(db), str(h / "knowledge.sql"))
        engram_backup.split_dump(str(h / "knowledge.sql"), str(h / "knowledge.sql.d"), cap_bytes=600)
        sh(h, "add", "-A", "--", "knowledge.sql.d")
        commit(f"split{i}", f"2026-0{i}-01T00:00:00+00:00")
        counts.append(count())
    conn.close()

    walked = series.knowledge_commits(h)
    assert len(walked) == 5 and len({s for s, _ in walked}) == 5, walked
    assert [m for m in (sh(h, "log", "--reverse", "--format=%s").splitlines())] == \
        ["old1", "old2", "transition", "split4", "split5"]
    registry = {"nodes_total": series.health_measurements.MeasurementDef(
        name="nodes_total", population="test-only node count",
        compute_fn=lambda c: c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], replay="graph")}
    got = []
    for sha, _ in walked:
        m, _unrep = series.replay_commit(h, sha, registry=registry)
        got.append(m["nodes_total"])
    assert got == counts
    # the first-commit-after helper counts the transition once too
    first = series._first_knowledge_commit_after(h, walked[1][0])
    assert first is not None and first[0] == walked[2][0]


# ---------------------------------------------------------------- 9: restore_drill dump-time bound

def markerless_split_home(tmp_path):
    h = make_home(tmp_path)
    strip_marker(h)
    commit_old(h)
    commit_split(h, date="2026-06-01T00:00:00+00:00")
    # an earlier commit of the dump gives the window its lower bound
    return h


def test_9_markerless_dump_with_split_head_gets_commit_window_from_git_and_from_a_matching_working_tree(tmp_path):
    h = markerless_split_home(tmp_path)
    assert b"engram-dumped-at" not in local_dump(h)[:200]
    rep = drill(h, tmp_path / "s1", from_git=True)
    assert rep.dump_time_source == "commit-window", rep.dump_time_source
    assert rep.dump_time.startswith("2026-06-01")
    rep2 = drill(h, tmp_path / "s2")
    assert rep2.dump_time_source == "commit-window", rep2.dump_time_source


def test_9b_a_modified_working_tree_dump_gets_mtime_fallback(tmp_path):
    h = markerless_split_home(tmp_path)
    with open(h / "knowledge.sql", "ab") as f:
        f.write(b"\n")
    rep = drill(h, tmp_path / "s")
    assert rep.dump_time_source == "mtime-fallback", rep.dump_time_source


def test_9c_the_old_single_file_layout_still_gets_commit_window(tmp_path):
    h = make_home(tmp_path)
    strip_marker(h)
    commit_old(h)
    assert drill(h, tmp_path / "s1").dump_time_source == "commit-window"
    assert drill(h, tmp_path / "s2", from_git=True).dump_time_source == "commit-window"


def test_9d_an_unreadable_committed_dump_means_no_window_not_a_crash(tmp_path):
    h = markerless_split_home(tmp_path)
    with mock.patch.object(rd.engram_backup, "read_committed_dump", side_effect=RuntimeError("boom")):
        rep = drill(h, tmp_path / "s")
    assert rep.dump_time_source == "mtime-fallback"


# ---------------------------------------------------------------- B4 directly, B7, B8

def test_b4_keep_unchanged_restores_the_committed_bytes_for_either_layout(tmp_path):
    for layout in ("old", "split"):
        h = make_home(tmp_path, f"k_{layout}")
        commit_old(h)
        if layout == "split":
            commit_split(h)
        committed = engram_backup.read_committed_dump("HEAD", repo_dir=str(h))
        time.sleep(0.01)
        engram_backup.dump_stripped(str(h / "knowledge.db"), str(h / "knowledge.sql"),
                                    dumped_at="2030-01-01T00:00:00.000000Z")
        assert local_dump(h) != committed
        runner = lambda *a, _h=h: subprocess.run(["git", "-C", str(_h), *a], capture_output=True, text=True)  # noqa: E731
        assert engram_backup.keep_committed_dump_if_unchanged(runner, h / "knowledge.sql") is True, layout
        assert local_dump(h) == committed, layout


def test_b4_keep_unchanged_keeps_the_fresh_dump_when_content_changed_or_nothing_is_committed(tmp_path):
    h = make_home(tmp_path)
    runner = lambda *a: subprocess.run(["git", "-C", str(h), *a], capture_output=True, text=True)  # noqa: E731
    fresh = local_dump(h)
    assert engram_backup.keep_committed_dump_if_unchanged(runner, h / "knowledge.sql") is False  # no repo
    commit_old(h)
    live_exec(h, "UPDATE nodes SET claim = 'changed' WHERE id = 'ob_0001'")
    engram_backup.dump_stripped(str(h / "knowledge.db"), str(h / "knowledge.sql"))
    changed = local_dump(h)
    assert engram_backup.keep_committed_dump_if_unchanged(runner, h / "knowledge.sql") is False
    assert local_dump(h) == changed != fresh


def test_b7_the_fix_script_stages_the_directory_and_ignores_the_single_file():
    text = (REPO_ROOT / "src" / "engram" / "tools" / "engram-fix-git-backup.sh").read_text()
    assert "knowledge.sql.d" in text and "/knowledge.sql" in text
    assert '"knowledge.sql" "session_log.md"' not in text


def test_b8_classify_push_docstring_names_both_causes_of_rejected_size():
    doc = engram_core._classify_push.__doc__
    assert "rejected-size" in doc and "history edit" in doc and "live file" in doc
