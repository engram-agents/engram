"""engram issue 2474, part 1: `inspect_raw.py --audit-evidence`, the read-only dead-evidence audit.

The contract is the audit contract on the issue (draft 1 as amended by draft 2). Every observation whose
`file://` evidence is no longer a regular file gets exactly one class:

  verifies_at_pin   the quote is in the blob at the stored git_sha, or in a file whose sha256 is the stored
                    content_hash
  candidate_only    the quote is in a file found through --map / --search-root, without a pin that verified,
                    or in the blob at the stored git_sha when that blob is not the stored content_hash
  unrecoverable     the rest, with a reason

Hermetic: every run has a temporary ENGRAM_HOME and HOME.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fake_owner import FakeOwner  # noqa: E402
from _owner_platform import requires_linux_owner  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engram_core  # noqa: E402
import engram_observation  # noqa: E402
import engramd_owner as eo  # noqa: E402

TOOL_PATH = REPO_ROOT / "src" / "engram" / "tools" / "inspect_raw.py"
FLAG_KEY = "inspect_raw_reads_via_owner"
SITE = "tools/inspect_raw.py:read_audit_rows"

V = "verifies_at_pin"
C = "candidate_only"
U = "unrecoverable"

R_BLOB = "quote found in the blob at the stored git_sha"
R_HASH = "a file matching the stored content_hash holds the quote"
R_NOPIN = "quote found in a file at a new path; no pin is stored"
R_PINFAIL = "the pin did not verify; quote found only in today's file"
R_NOFILE = "no file found"
R_ABSENT = "quote absent"
R_NOREV = "pinned revision not found in the repositories searched"
R_NOQUOTE = "no quote stored"
R_REL = "relative path"
R_OFFHASH = "quote found in the blob at the stored git_sha, but its hash is not the stored content_hash"

QUOTE = "the frobnicator returns seven on an empty input"
BODY = f"# notes\n\n{QUOTE}\n"
CHANGED = "# notes\n\nthe frobnicator now raises on an empty input\n"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return env


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=_git_env()).stdout.strip()


def write(path: Path, text: str = BODY) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def make_repo(root: Path, files: dict) -> str:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    for rel, text in files.items():
        write(root / rel, text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "one")
    return git(root, "rev-parse", "HEAD")


class World:
    """A temporary home with a real-schema store, plus a directory for cited and searched trees."""

    def __init__(self, base: Path, home: Path):
        self.base = base
        self.home = home
        self.db = home / "knowledge.db"
        self.trees = base / "trees"
        self.trees.mkdir()
        self._n = 0
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        engram_core._run_db_one_time_setup(conn)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()

    def add(self, path, *, quote=QUOTE, git_sha=None, content_hash=None, url=None, status="active",
            is_current=1, ntype="observation_factual", metadata=None) -> str:
        self._n += 1
        nid, ev = f"ob_x{self._n}", f"ev_x{self._n}"
        meta = {"source_class": "external"}
        if git_sha is not None:
            meta["git_sha"] = git_sha
        if content_hash is not None:
            meta["content_hash"] = content_hash
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO nodes (id, type, created_at, source_url) VALUES (?, 'evidence', '2026-01-01', ?)",
                     (ev, url if url is not None else f"file://{path}"))
        conn.execute(
            "INSERT INTO nodes (id, type, claim, created_at, evidence_id, quoted_text, status, is_current, "
            "metadata) VALUES (?, ?, 'a claim', '2026-01-01', ?, ?, ?, ?, ?)",
            (nid, ntype, ev, quote, status, is_current,
             metadata if metadata is not None else json.dumps(meta)))
        conn.commit()
        conn.close()
        return nid

    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR", "PYTHONPATH") and not k.startswith("GIT_")}
        env.update(ENGRAM_HOME=str(self.home), HOME=str(self.base / "userhome"), PYTHONDONTWRITEBYTECODE="1")
        return env

    def cli(self, *args: str):
        return subprocess.run([sys.executable, str(TOOL_PATH), *args], capture_output=True, text=True,
                              env=self.env(), timeout=120)

    def audit(self, *args: str) -> dict:
        r = self.cli("--audit-evidence", *args)
        assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
        return json.loads(r.stdout)

    def row(self, nid: str, *args: str) -> dict:
        rows = [x for x in self.audit(*args)["rows"] if x["id"] == nid]
        assert len(rows) == 1, rows
        return rows[0]


@pytest.fixture
def world(tmp_path):
    # A SHORT home: the owner socket lives at <home>/run/engramd.sock and AF_UNIX paths are capped.
    with tempfile.TemporaryDirectory(prefix="ea-", dir="/tmp") as home:
        yield World(Path(os.path.realpath(tmp_path)), Path(home))


def classed(row: dict) -> tuple:
    return row["class"], row["reason"]


# ---- population and output shape ------------------------------------------------------------

def test_population_counts_come_first_and_statuses_are_listed(world):
    alive = write(world.trees / "alive.md")
    gone = world.trees / "gone.md"
    world.add(alive)
    a = world.add(gone)
    b = world.add(gone, status="retracted", is_current=0)
    c = world.add(gone, is_current=0, ntype="observation_predictive")
    world.add("", url="https://example.invalid/page")
    world.add(gone, ntype="derivation")  # not an observation
    out = world.audit()
    assert next(iter(out)) == "population"
    assert out["population"] == {"observations": 5, "with_file_evidence": 4, "dead": 3,
                                 V: 0, C: 0, U: 3}
    assert out["search_roots"] == [] and out["maps"] == []
    rows = {x["id"]: x for x in out["rows"]}
    assert sorted(rows) == sorted([a, b, c])
    assert (rows[a]["status"], rows[a]["is_current"]) == ("active", 1)
    assert (rows[b]["status"], rows[b]["is_current"]) == ("retracted", 0)
    assert rows[c]["is_current"] == 0
    assert rows[a]["old_path"] == str(gone)


def test_a_directory_at_the_cited_path_is_dead(world):
    (world.trees / "isdir.md").mkdir()
    world.add(world.trees / "isdir.md")
    assert world.audit()["population"]["dead"] == 1


def test_with_neither_option_the_output_says_no_root_was_given(world):
    world.add(world.trees / "gone.md")
    assert "no --search-root" in world.audit()["note"]
    assert world.audit("--search-root", str(world.trees))["note"] is None


# ---- verifies_at_pin ------------------------------------------------------------------------

def test_blob_pin_in_the_repository_of_the_nearest_existing_directory(world):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"docs/x.md": BODY})
    git(repo, "mv", "docs/x.md", "docs/y.md")
    git(repo, "commit", "-q", "-m", "move")
    row = world.row(world.add(repo / "docs" / "x.md", git_sha=sha))
    assert classed(row) == (V, R_BLOB)
    assert (row["found_repo"], row["found_path"], row["git_sha"], row["match"]) == (
        str(repo), "docs/x.md", sha, "exact")


@pytest.mark.parametrize("option", ["search_root", "map"])
def test_blob_pin_in_a_moved_repository(world, option):
    new = world.trees / "elsewhere" / "proj"
    sha = make_repo(new, {"docs/x.md": BODY})
    (new / "docs" / "x.md").unlink()  # only the blob holds it now
    old = world.trees / "was" / "proj" / "docs" / "x.md"
    nid = world.add(old, git_sha=sha)
    args = (["--search-root", str(world.trees / "elsewhere")] if option == "search_root"
            else ["--map", f"{world.trees / 'was'}={world.trees / 'elsewhere'}"])
    assert classed(world.row(nid, *args)) == (V, R_BLOB)
    assert classed(world.row(nid))[0] == U  # without the option nothing outside is searched


@pytest.mark.parametrize("option", ["search_root", "map"])
def test_hash_pin_on_a_file_at_a_new_path(world, option):
    new = write(world.trees / "new" / "x.md")
    nid = world.add(world.trees / "old" / "x.md", content_hash=sha256(BODY).upper())
    args = (["--search-root", str(world.trees / "new")] if option == "search_root"
            else ["--map", f"{world.trees / 'old'}={world.trees / 'new'}"])
    row = world.row(nid, *args)
    assert classed(row) == (V, R_HASH)
    assert row["found_path"] == str(new)


def test_hash_pin_finds_a_renamed_file_under_a_root(world):
    new = write(world.trees / "root" / "renamed.txt")
    nid = world.add(world.trees / "old" / "x.md", content_hash=sha256(BODY))
    assert world.row(nid, "--search-root", str(world.trees / "root"))["found_path"] == str(new)


def test_a_matching_hash_without_the_quote_is_not_verified(world):
    write(world.trees / "new" / "x.md", CHANGED)
    nid = world.add(world.trees / "old" / "x.md", content_hash=sha256(CHANGED))
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_ABSENT)


def test_a_mapped_candidate_does_not_hide_a_pin_hit_under_a_search_root(world):
    write(world.trees / "mapped" / "x.md", QUOTE + " and more\n")
    pinned = write(world.trees / "root" / "x.md")
    nid = world.add(world.trees / "old" / "x.md", content_hash=sha256(BODY))
    row = world.row(nid, "--map", f"{world.trees / 'old'}={world.trees / 'mapped'}",
                    "--search-root", str(world.trees / "root"))
    assert classed(row) == (V, R_HASH)
    assert row["found_path"] == str(pinned)


# ---- the matcher ----------------------------------------------------------------------------

def test_a_normalised_hit_is_recorded_as_normalised(world):
    write(world.trees / "new" / "x.md", "the  frobnicator returns\nseven on an empty input\n")
    nid = world.add(world.trees / "old" / "x.md")
    assert world.row(nid, "--search-root", str(world.trees / "new"))["match"] == "normalised"


def test_the_json_escaping_of_the_write_path_applies_to_a_blob(world):
    quote = 'he said "seven"\nthen left'
    repo = world.trees / "proj"
    sha = make_repo(repo, {"log.jsonl": json.dumps({"text": quote}) + "\n"})
    (repo / "log.jsonl").unlink()
    row = world.row(world.add(repo / "log.jsonl", quote=quote, git_sha=sha))
    assert (row["class"], row["match"]) == (V, "exact")


def test_no_content_is_never_a_hit():
    match = engram_observation._match_quote_in_content
    assert match(QUOTE, None, "x.md") is None
    assert match("", None, "x.md") is None
    assert match(QUOTE, "", "x.md") is None
    assert match(QUOTE, BODY, "x.md") == "exact"


def test_the_write_path_uses_the_same_comparison(tmp_path, monkeypatch):
    src = write(tmp_path / "x.md")
    seen = []
    real = engram_observation._match_quote_in_content

    def spy(*args):
        seen.append(args)
        return real(*args)

    monkeypatch.setattr(engram_observation, "_match_quote_in_content", spy)
    assert engram_observation._verify_quote_in_source(f"file://{src}", QUOTE) is None
    assert seen == [(QUOTE, BODY, str(src))]


# ---- candidate_only -------------------------------------------------------------------------

@pytest.mark.parametrize("option", ["search_root", "map"])
def test_quote_in_a_file_at_a_new_path_without_a_pin(world, option):
    new = write(world.trees / "new" / "x.md")
    nid = world.add(world.trees / "old" / "x.md")
    args = (["--search-root", str(world.trees / "new")] if option == "search_root"
            else ["--map", f"{world.trees / 'old'}={world.trees / 'new'}"])
    row = world.row(nid, *args)
    assert classed(row) == (C, R_NOPIN)
    assert row["found_path"] == str(new) and row["git_sha"] is None and row["content_hash"] is None


@pytest.mark.parametrize("pin", [{"git_sha": "0123456789" * 4}, {"content_hash": "0" * 64}],
                         ids=["git_sha", "content_hash"])
def test_a_pin_that_did_not_verify_is_never_read_as_verified(world, pin):
    write(world.trees / "new" / "x.md", BODY + "changed under it\n")
    nid = world.add(world.trees / "old" / "x.md", **pin)
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (C, R_PINFAIL)


# ---- moved, then changed (the measured shape) -----------------------------------------------

@pytest.mark.parametrize("case", ["blob_reachable", "blob_gone_quote_kept", "blob_gone_quote_changed"])
def test_moved_then_changed_never_verifies_without_the_pinned_blob(world, case):
    repo = world.trees / "new" / "proj"
    today = BODY + "more\n" if case == "blob_gone_quote_kept" else CHANGED
    if case == "blob_reachable":
        sha = make_repo(repo, {"x.md": BODY})
        write(repo / "x.md", today)
    else:
        make_repo(repo, {"x.md": today})  # fresh history: the pinned commit is not here
        sha = "ab" * 20
    nid = world.add(world.trees / "old" / "proj" / "x.md", git_sha=sha, content_hash=sha256(BODY))
    got = classed(world.row(nid, "--search-root", str(world.trees / "new")))
    assert got == {"blob_reachable": (V, R_BLOB), "blob_gone_quote_kept": (C, R_PINFAIL),
                   "blob_gone_quote_changed": (U, R_NOREV)}[case]


# ---- unrecoverable --------------------------------------------------------------------------

def test_no_file_found(world):
    nid = world.add(world.trees / "gone.md")
    assert classed(world.row(nid, "--search-root", str(world.trees))) == (U, R_NOFILE)


def test_quote_absent(world):
    write(world.trees / "new" / "x.md", CHANGED)
    nid = world.add(world.trees / "old" / "x.md")
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_ABSENT)


def test_pinned_revision_not_found(world):
    make_repo(world.trees / "proj", {"other.md": "o\n"})
    nid = world.add(world.trees / "proj" / "x.md", git_sha="ab" * 20)
    assert classed(world.row(nid)) == (U, R_NOREV)


def test_pin_present_but_no_repository_reachable(world):
    nid = world.add(world.trees / "gone" / "x.md", git_sha="ab" * 20, content_hash="0" * 64)
    assert classed(world.row(nid)) == (U, R_NOREV)


@pytest.mark.parametrize("quote", [None, "", "  \n\t ", "​"], ids=["null", "empty", "space", "zero_width"])
def test_no_quote_stored(world, quote):
    write(world.trees / "new" / "x.md")
    nid = world.add(world.trees / "old" / "x.md", quote=quote, content_hash=sha256(BODY))
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_NOQUOTE)


def test_relative_path_is_never_looked_up(world):
    write(world.trees / "x.md")
    nid = world.add("", url="file://x.md")
    row = world.row(nid, "--search-root", str(world.trees))
    assert classed(row) == (U, R_REL)


# ---- suffixes ------------------------------------------------------------------------------

def test_the_longest_suffix_at_the_commit_with_no_fallback(world):
    repo = world.trees / "new" / "proj"
    sha = make_repo(repo, {"docs/README.md": CHANGED, "README.md": BODY})
    for f in ("docs/README.md", "README.md"):
        (repo / f).unlink()
    nid = world.add(world.trees / "old" / "proj" / "docs" / "README.md", git_sha=sha)
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_ABSENT)


def test_the_longest_suffix_among_files_under_a_root(world):
    write(world.trees / "new" / "docs" / "README.md", CHANGED)
    write(world.trees / "new" / "README.md")
    nid = world.add(world.trees / "old" / "docs" / "README.md")
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_ABSENT)


# ---- cross-repository citations -------------------------------------------------------------

@pytest.mark.parametrize("hash_matches", [True, False])
def test_a_moved_cross_repository_citation(world, hash_matches):
    other = make_repo(world.trees / "canonical", {"copy/x.md": BODY})  # the commit the pin names
    make_repo(world.trees / "new" / "cited", {"x.md": BODY if hash_matches else CHANGED})
    nid = world.add(world.trees / "old" / "cited" / "x.md", git_sha=other, content_hash=sha256(BODY))
    got = classed(world.row(nid, "--search-root", str(world.trees / "new")))
    assert got == ((V, R_HASH) if hash_matches else (U, R_NOREV))


# ---- git safety -----------------------------------------------------------------------------

BAD_SHAS = ["HEAD", "--output=/nonexistent", "-p", "main", "ab" * 20 + "^", "abc:x", "", "zz" * 20]


def test_a_stored_sha_that_is_not_hex_never_reaches_git(world, monkeypatch):
    repo = world.trees / "proj"
    make_repo(repo, {"x.md": BODY})
    (repo / "x.md").unlink()
    ids = [world.add(repo / "x.md", git_sha=s) for s in BAD_SHAS]
    calls = []
    real_run = subprocess.run

    def spy(argv, *a, **k):
        calls.append((list(argv), k.get("env")))
        return real_run(argv, *a, **k)

    monkeypatch.setenv("ENGRAM_HOME", str(world.home))
    spec = importlib.util.spec_from_file_location("inspect_raw_2474", str(TOOL_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(subprocess, "run", spy)
    out = mod.audit_evidence(mod.read_audit_rows(world.db), [], [])
    assert {x["id"]: x["class"] for x in out["rows"]} == {i: U for i in ids}
    for argv, env in calls:
        assert argv[0] == "git", argv
        if argv[1:] == ["--version"]:  # the can-git-run probe carries no store value
            continue
        rest = argv[3:] if argv[1] == "-C" else argv[2:]
        assert argv[1] == "-C" or argv[1].startswith("--git-dir="), argv
        assert rest[0] in ("rev-parse", "cat-file"), argv
        assert not any(s and s in arg for s in BAD_SHAS if s != "-p" for arg in rest[1:]), argv
        assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_NO_REPLACE_OBJECTS"] == "1"


def test_a_branch_named_like_a_hex_sha_is_not_the_pin(world):
    repo = world.trees / "proj"
    make_repo(repo, {"x.md": BODY})
    git(repo, "branch", "beefbee")
    (repo / "x.md").unlink()
    assert classed(world.row(world.add(repo / "x.md", git_sha="beefbee"))) == (U, R_NOREV)


# ---- read only ------------------------------------------------------------------------------

def _snapshot(*roots: Path) -> dict:
    seen = {}
    for root in roots:
        for dirpath, dirs, files in os.walk(root):
            for name in dirs + files:
                p = Path(dirpath) / name
                seen[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
    return seen


def test_store_and_searched_trees_are_byte_identical_after_a_run(world):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY, "y.md": CHANGED})
    os.utime(repo / "y.md", (1, 1))  # a stat-dirty index must not be refreshed
    (repo / "x.md").unlink()
    write(world.trees / "plain" / "x.md")
    world.add(repo / "x.md", git_sha=sha, content_hash=sha256(BODY))
    world.add(world.trees / "old" / "x.md", content_hash="0" * 64)
    before = _snapshot(world.home, world.trees)
    out = world.audit("--search-root", str(world.trees))
    assert out["population"]["dead"] == 2
    assert _snapshot(world.home, world.trees) == before


# ---- usage and unreadable store -------------------------------------------------------------

@pytest.mark.parametrize("args", [
    ["--audit-evidence", "ob_x1"],
    ["--audit-evidence", "--field", "git_sha"],
    ["--audit-evidence", "--map", "no-equals"],
    ["--audit-evidence", "--map", "=new"],
    ["--audit-evidence", "--map", "old="],
    ["--audit-evidence", "--search-root", "/nonexistent-root-for-this-test"],
    ["ob_x1", "--map", "a=b"],
    ["ob_x1", "--search-root", "."],
    [],
], ids=lambda a: " ".join(a) or "no_args")
def test_usage_errors_exit_2_with_empty_stdout(world, args):
    world.add(world.trees / "gone.md")
    r = world.cli(*args)
    assert (r.returncode, r.stdout) == (2, ""), (r.returncode, r.stdout, r.stderr)


@pytest.mark.parametrize("case", ["missing", "garbage", "directory"])
def test_an_unreadable_store_exits_3_with_empty_stdout(world, case):
    world.db.unlink()
    if case == "garbage":
        world.db.write_bytes(b"not a database" * 100)
    elif case == "directory":
        world.db.mkdir()
    r = world.cli("--audit-evidence")
    assert (r.returncode, r.stdout) == (3, ""), (r.returncode, r.stdout, r.stderr)
    assert case != "missing" or not world.db.exists()


# ---- the owner read -------------------------------------------------------------------------

def set_flag(world: World, value: bool) -> None:
    (world.home / "config.json").write_text(json.dumps({"engramd": {FLAG_KEY: value}}), encoding="utf-8")


class AnsweringOwner(FakeOwner):
    def __init__(self, home, answer):
        super().__init__(home)
        self._fixed = answer

    def _answer(self, request):
        if request.get("method") == "ping":
            return {"status": "ok", "result": "pong"}
        return self._fixed


def _assert_exit_3(r):
    assert (r.returncode, r.stdout) == (3, ""), (r.returncode, r.stdout, r.stderr)
    assert "InspectRawOwnerReadError" in r.stderr and len(r.stderr.strip().splitlines()) == 1, r.stderr


def test_owner_down_exits_3(world):
    set_flag(world, True)
    _assert_exit_3(world.cli("--audit-evidence"))


GOOD = ["ob_x1", "active", 1, "file:///x", "q", "{}"]
ANSWERS = {
    "refused": {"status": "rejected", "reason": "deadline_exceeded", "detail": "d", "remedy": "r"},
    "unregistered": {"status": "rejected", "reason": "unregistered_template", "detail": "d", "remedy": "r"},
    "not_a_list": {"status": "ok", "result": "nope"},
    "short_row": {"status": "ok", "result": [GOOD[:5]]},
    "null_id": {"status": "ok", "result": [[None] + GOOD[1:]]},
    "int_url": {"status": "ok", "result": [GOOD[:3] + [5] + GOOD[4:]]},
    "int_quote": {"status": "ok", "result": [GOOD[:4] + [5] + GOOD[5:]]},
    "str_is_current": {"status": "ok", "result": [GOOD[:2] + ["1"] + GOOD[3:]]},
    "same_id_twice": {"status": "ok", "result": [GOOD, GOOD]},
}


@pytest.mark.parametrize("case", sorted(ANSWERS))
def test_a_refusing_or_malformed_owner_exits_3(world, case):
    set_flag(world, True)
    with AnsweringOwner(world.home, ANSWERS[case]):
        _assert_exit_3(world.cli("--audit-evidence"))


@requires_linux_owner
def test_the_owner_read_gives_the_same_output_as_the_direct_read(world):
    write(world.trees / "new" / "x.md")
    world.add(world.trees / "old" / "x.md")
    world.add("", url="https://example.invalid/page")
    args = ("--audit-evidence", "--search-root", str(world.trees / "new"))
    set_flag(world, False)
    off = world.cli(*args)
    set_flag(world, True)
    owner = eo.EngramdOwner(world.home, request_deadline=5.0)
    owner.start(install_signal_handlers=False)
    try:
        on = world.cli(*args)
    finally:
        owner.stop()
    assert off.returncode == 0 and (on.returncode, on.stdout) == (0, off.stdout), (on.stderr, off.stderr)


# ---- registration ---------------------------------------------------------------------------

def test_the_audit_statement_is_registered_under_its_own_site(monkeypatch, tmp_path):
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("inspect_raw_2474_reg", str(TOOL_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    data = json.loads((REPO_ROOT / "src" / "engram" / "engramd_read_templates.json").read_text())
    hits = [t for t in data["templates"] if t["sql"] == mod._AUDIT_SQL]
    assert len(hits) == 1 and hits[0]["sites"] == [SITE], hits
    cfg = json.loads((REPO_ROOT / "tools" / "engramd_read_scan.config.json").read_text())
    assert SITE in cfg["roots"]


# ---- review round: the pin names one file (content_hash) ------------------------------------

def test_a_cross_repository_pin_never_verifies_a_root_file_of_the_same_name(world):
    sha = make_repo(world.trees / "new" / "canonical", {"copy/README.md": CHANGED, "README.md": BODY})
    for f in ("copy/README.md", "README.md"):
        (world.trees / "new" / "canonical" / f).unlink()
    nid = world.add(world.trees / "old" / "cited" / "README.md", git_sha=sha, content_hash=sha256(CHANGED))
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (C, R_OFFHASH)


def test_a_citation_through_a_directory_symlink_never_verifies_a_root_file(world):
    repo = world.trees / "proj"
    pinned = BODY + "the package copy\n"
    write(repo / "pkg" / "README.md", pinned)
    (repo / "current").symlink_to("pkg", target_is_directory=True)
    sha = make_repo(repo, {"README.md": BODY})
    (repo / "pkg" / "README.md").unlink()
    (repo / "README.md").unlink()
    nid = world.add(repo / "current" / "README.md", git_sha=sha, content_hash=sha256(pinned))
    assert classed(world.row(nid)) == (C, R_OFFHASH)


# ---- review round: nothing under-reported silently ------------------------------------------

def git_wrapper(world: World, script: str) -> Path:
    exe = write(world.base / "fakegit", f"#!/bin/sh\n{script}\n")
    exe.chmod(0o755)
    return exe


def cli_with(world: World, extra: dict, *args: str, timeout: int = 120):
    return subprocess.run([sys.executable, str(TOOL_PATH), "--audit-evidence", *args], capture_output=True,
                          text=True, env={**world.env(), **extra}, timeout=timeout)


@pytest.mark.parametrize("how", ["missing", "fails"])
def test_git_that_cannot_run_at_all_exits_3(world, how):
    world.add(world.trees / "gone.md")
    exe = world.base / "no-such-git" if how == "missing" else git_wrapper(world, "exit 1")
    r = cli_with(world, {"ENGRAM_GIT_EXE": str(exe)})
    assert (r.returncode, r.stdout) == (3, ""), (r.returncode, r.stdout, r.stderr)
    errors = [line for line in r.stderr.splitlines() if line.startswith("ERROR")]
    assert len(errors) == 1 and "GitUnavailable" in errors[0], r.stderr
    assert r.stderr.strip().splitlines() == errors, r.stderr


def test_a_git_call_that_cannot_spawn_is_counted(world):
    world.add(world.trees / "gone.md", git_sha="ab" * 20)
    exe = git_wrapper(world, 'if [ "$1" = --version ]; then rm "$0"; fi')
    r = cli_with(world, {"ENGRAM_GIT_EXE": str(exe)})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["git_errors"] >= 1


def load_tool(world, monkeypatch, name):
    monkeypatch.setenv("ENGRAM_HOME", str(world.home))
    spec = importlib.util.spec_from_file_location(name, str(TOOL_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_git_call_that_times_out_is_counted_and_a_missing_object_is_not(world, monkeypatch):
    repo = world.trees / "proj"
    make_repo(repo, {"x.md": BODY})
    (repo / "x.md").unlink()
    world.add(repo / "x.md", git_sha="ab" * 20)
    mod = load_tool(world, monkeypatch, "inspect_raw_2474_timeout")
    rows = mod.read_audit_rows(world.db)
    assert mod.audit_evidence(rows, [], [])["git_errors"] == 0  # "object not found" is an answer
    real_run = subprocess.run

    def slow(argv, *a, **k):
        if "--version" in argv:
            return real_run(argv, *a, **k)
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(subprocess, "run", slow)
    assert mod.audit_evidence(rows, [], [])["git_errors"] >= 1


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_unreadable_files_and_directories_are_counted_once_each(world):
    locked = write(world.trees / "new" / "x.md")
    closed = world.trees / "new" / "closed"
    write(closed / "y.md")
    world.add(world.trees / "old" / "x.md", content_hash="0" * 64)
    world.add(world.trees / "old" / "x.md")
    locked.chmod(0)
    closed.chmod(0)
    try:
        out = world.audit("--map", f"{world.trees / 'old'}={world.trees / 'new'}",
                          "--search-root", str(world.trees / "new"))
    finally:
        locked.chmod(0o644)
        closed.chmod(0o755)
    assert out["unreadable_paths"] == 2


def test_a_directory_that_only_looks_like_a_bare_repository_is_searched(world):
    top = world.trees / "root" / "data"
    for d in ("objects", "refs"):
        (top / d).mkdir(parents=True)
    write(top / "HEAD", "not a ref\n")
    inside = write(top / "objects" / "x.md")
    row = world.row(world.add(world.trees / "old" / "x.md"), "--search-root", str(world.trees / "root"))
    assert classed(row) == (C, R_NOPIN) and row["found_path"] == str(inside)


def test_a_search_root_inside_a_repository_tries_that_repository(world):
    repo = world.trees / "new" / "proj"
    sha = make_repo(repo, {"docs/x.md": BODY, "sub/keep": "k\n"})
    (repo / "docs" / "x.md").unlink()
    nid = world.add(world.trees / "old" / "proj" / "docs" / "x.md", git_sha=sha)
    row = world.row(nid, "--search-root", str(repo / "sub"))
    assert classed(row) == (V, R_BLOB) and row["found_repo"] == str(repo)


@pytest.mark.parametrize("target", ["other", "nonexistent"])
def test_a_core_worktree_pointing_elsewhere_keeps_the_pin(world, target):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    (world.trees / "other").mkdir()
    git(repo, "config", "core.worktree", str(world.trees / target))
    (repo / "x.md").unlink()
    row = world.row(world.add(repo / "x.md", git_sha=sha))
    assert classed(row) == (V, R_BLOB) and row["found_repo"] == str(repo)


def test_each_map_reports_how_many_dead_paths_it_matched(world):
    world.add(world.trees / "old" / "x.md")
    world.add(world.trees / "old" / "y.md", quote=None)
    world.add(write(world.trees / "old" / "alive.md"))
    out = world.audit("--map", f"{world.trees / 'old'}=/n1", "--map", f"{world.trees / 'typo'}=/n2")
    assert [m["matched"] for m in out["maps"]] == [2, 0]


def test_a_stored_sha_shorter_than_seven_is_not_a_pin(world):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    (repo / "x.md").unlink()
    short, long_enough = world.add(repo / "x.md", git_sha=sha[:6]), world.add(repo / "x.md", git_sha=sha[:7])
    assert world.row(short)["class"] == U
    assert classed(world.row(long_enough)) == (V, R_BLOB)


@pytest.mark.parametrize("how", ["garbage_store", "owner_down"])
def test_the_audit_read_error_does_not_speak_of_a_node(world, how):
    if how == "garbage_store":
        world.db.write_bytes(b"not a database" * 100)
    else:
        set_flag(world, True)
    r = world.cli("--audit-evidence")
    assert r.returncode == 3 and "node not found" not in r.stderr, r.stderr


# ---- review round: behaviour that had no discriminating cell --------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX shell wrapper")
@pytest.mark.parametrize("ignored", ["none", "GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL"])
def test_a_partial_clone_never_runs_a_fetch_command(world, ignored):
    """Either guard alone must hold: `ignored` stands for a git that does not honor that variable."""
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    blob = git(repo, "rev-parse", f"{sha}:x.md")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    (repo / "x.md").unlink()
    marker = world.base / "fetched"
    for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                       ("remote.origin.promisor", "true"), ("remote.origin.url", f"ext::touch {marker}"),
                       ("protocol.ext.allow", "always")):
        git(repo, "config", key, value)
    world.add(repo / "x.md", git_sha=sha)
    before = _snapshot(world.home, world.trees)
    unset = "" if ignored == "none" else f"unset {ignored}\n"
    r = cli_with(world, {"ENGRAM_GIT_EXE": str(git_wrapper(world, unset + 'exec git "$@"'))})
    assert r.returncode == 0, r.stderr
    after = _snapshot(world.home, world.trees)
    assert not marker.exists()
    if ignored != "GIT_NO_LAZY_FETCH":  # without it git may still note the filter in the clone's config
        assert after == before


def test_an_inherited_git_dir_is_ignored(world):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    make_repo(world.trees / "decoy", {"o.md": "o\n"})
    (repo / "x.md").unlink()
    world.add(repo / "x.md", git_sha=sha)
    r = cli_with(world, {"GIT_DIR": str(world.trees / "decoy" / ".git")})
    assert json.loads(r.stdout)["rows"][0]["class"] == V, (r.stdout, r.stderr)


def test_a_symlinked_file_under_a_root_is_not_read(world):
    target = write(world.trees / "outside" / "x.md")
    (world.trees / "root").mkdir()
    (world.trees / "root" / "x.md").symlink_to(target)
    nid = world.add(world.trees / "old" / "x.md", content_hash=sha256(BODY))
    assert classed(world.row(nid, "--search-root", str(world.trees / "root"))) == (U, R_NOFILE)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_at_a_mapped_path_does_not_hang(world):
    (world.trees / "new").mkdir()
    os.mkfifo(world.trees / "new" / "x.md")
    world.add(world.trees / "old" / "x.md", content_hash=sha256(BODY))
    r = cli_with(world, {}, "--map", f"{world.trees / 'old'}={world.trees / 'new'}", timeout=30)
    assert json.loads(r.stdout)["rows"][0]["reason"] == R_NOFILE, (r.stdout, r.stderr)


def test_a_crlf_blob_verifies_as_exact(world):
    quote = "first line\nsecond line"
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": "first line\r\nsecond line\r\n"})
    (repo / "x.md").unlink()
    row = world.row(world.add(repo / "x.md", quote=quote, git_sha=sha))
    assert (row["class"], row["match"]) == (V, "exact")


def test_a_bare_repository_under_a_root(world):
    sha = make_repo(world.trees / "src", {"x.md": BODY})
    bare = world.trees / "root" / "proj.git"
    git(world.trees, "clone", "-q", "--bare", str(world.trees / "src"), str(bare))
    nid = world.add(world.trees / "old" / "x.md", git_sha=sha)
    row = world.row(nid, "--search-root", str(world.trees / "root"))
    assert classed(row) == (V, R_BLOB) and row["found_repo"] == str(bare)


def test_a_mapped_path_contributes_to_the_blob_suffix_search(world):
    repo = world.trees / "new" / "proj"
    sha = make_repo(repo, {"docs/x.md": BODY})
    (repo / "docs" / "x.md").unlink()
    nid = world.add(world.trees / "was" / "olddir" / "x.md", git_sha=sha)
    row = world.row(nid, "--map", f"{world.trees / 'was' / 'olddir'}={repo / 'docs'}")
    assert classed(row) == (V, R_BLOB) and row["found_path"] == "docs/x.md"


def test_a_map_prefix_ends_at_a_path_boundary(world):
    write(world.trees / "newb" / "x.md")
    nid = world.add(world.trees / "ab" / "x.md")
    args = ("--map", f"{world.trees / 'a'}={world.trees / 'new'}")
    assert classed(world.row(nid, *args)) == (U, R_NOFILE)
    assert world.audit(*args)["maps"][0]["matched"] == 0


@pytest.mark.parametrize("shallow", ["README.md", "zzz/README.md"], ids=["shallow_first", "deep_first"])
def test_no_shorter_tail_fallback_among_root_files_in_either_walk_order(world, shallow):
    write(world.trees / "new" / "docs" / "README.md", CHANGED)
    write(world.trees / "new" / shallow)
    nid = world.add(world.trees / "old" / "docs" / "README.md")
    assert classed(world.row(nid, "--search-root", str(world.trees / "new"))) == (U, R_ABSENT)


# ---- round 2: the quote at the pin under another hash ---------------------------------------

@pytest.mark.parametrize("case", ["older_sha", "end_of_line"])
def test_a_blob_at_the_pin_with_another_hash_says_so(world, case):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"docs/x.md": BODY})
    if case == "older_sha":
        later = BODY + "more\n"
        write(repo / "docs" / "x.md", later)
        git(repo, "commit", "-q", "-am", "two")
    else:
        later = BODY.replace("\n", "\r\n")
    (repo / "docs" / "x.md").unlink()
    row = world.row(world.add(repo / "docs" / "x.md", git_sha=sha, content_hash=sha256(later)))
    assert classed(row) == (C, R_OFFHASH)
    assert (row["found_repo"], row["found_path"], row["git_sha"], row["match"], row["content_hash"]) == (
        str(repo), "docs/x.md", sha, "exact", None)


def _off_hash_pin(world) -> tuple:
    """A repository whose blob at the pin holds the quote under another hash than the stored one."""
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    (repo / "x.md").unlink()
    later = BODY + "more\n"
    return world.add(repo / "x.md", git_sha=sha, content_hash=sha256(later)), later


def test_a_real_pin_hit_elsewhere_outranks_the_off_hash_blob(world):
    nid, later = _off_hash_pin(world)
    pinned = write(world.trees / "root" / "x.md", later)
    row = world.row(nid, "--search-root", str(world.trees / "root"))
    assert classed(row) == (V, R_HASH) and row["found_path"] == str(pinned)
    assert row["found_repo"] is None and row["git_sha"] is None


def test_the_off_hash_blob_outranks_a_plain_new_path_candidate(world):
    nid, _later = _off_hash_pin(world)
    write(world.trees / "new" / "x.md")
    row = world.row(nid, "--map", f"{world.trees / 'proj'}={world.trees / 'new'}")
    assert classed(row) == (C, R_OFFHASH) and row["found_path"] == "x.md"


# ---- round 2: bare-repository identity ------------------------------------------------------

def test_a_search_root_typed_in_another_case_keeps_a_bare_pin(world):
    sha = make_repo(world.trees / "src", {"x.md": BODY})
    bare = world.trees / "Root" / "proj.git"
    bare.parent.mkdir()
    git(world.trees, "clone", "-q", "--bare", str(world.trees / "src"), str(bare))
    typed = world.trees / "root"
    if not typed.is_dir():
        pytest.skip("case-sensitive filesystem")
    nid = world.add(world.trees / "old" / "x.md", git_sha=sha)
    row = world.row(nid, "--search-root", str(typed))
    assert classed(row) == (V, R_BLOB) and os.path.samefile(row["found_repo"], bare)


def test_a_look_alike_inside_a_repository_is_searched(world):
    make_repo(world.trees / "root", {"keep.md": "k\n"})
    top = world.trees / "root" / "data"
    for d in ("objects", "refs"):
        (top / d).mkdir(parents=True)
    write(top / "HEAD", "not a ref\n")
    inside = write(top / "objects" / "x.md")
    row = world.row(world.add(world.trees / "old" / "x.md"), "--search-root", str(world.trees / "root"))
    assert classed(row) == (C, R_NOPIN) and row["found_path"] == str(inside)


# ---- round 2: short stored sha --------------------------------------------------------------

def test_a_stored_content_hash_admits_a_sha_of_four_characters(world):
    repo = world.trees / "proj"
    sha = make_repo(repo, {"x.md": BODY})
    (repo / "x.md").unlink()
    four = world.add(repo / "x.md", git_sha=sha[:4], content_hash=sha256(BODY))
    three = world.add(repo / "x.md", git_sha=sha[:3], content_hash=sha256(BODY))
    assert classed(world.row(four)) == (V, R_BLOB)
    assert classed(world.row(three)) == (U, R_NOFILE)


# ---- round 2: counters and wording that had no discriminating cell --------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX shell wrapper")
def test_a_git_call_killed_by_a_signal_is_counted(world):
    world.add(world.trees / "gone.md", git_sha="ab" * 20)
    exe = git_wrapper(world, 'if [ "$1" != --version ]; then kill -9 $$; fi')
    r = cli_with(world, {"ENGRAM_GIT_EXE": str(exe)})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["git_errors"] >= 1


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_a_cited_path_that_cannot_be_checked_is_counted(world):
    closed = world.trees / "closed"
    write(closed / "x.md")
    world.add(closed / "x.md")
    closed.chmod(0)
    try:
        out = world.audit()
    finally:
        closed.chmod(0o755)
    assert out["unreadable_paths"] == 1


def test_a_malformed_owner_row_is_refused_in_the_audits_words(world):
    set_flag(world, True)
    with AnsweringOwner(world.home, ANSWERS["short_row"]):
        r = world.cli("--audit-evidence")
    _assert_exit_3(r)
    assert "a graph with no dead evidence" in r.stderr and "node not found" not in r.stderr, r.stderr


# ---- round 2: nits --------------------------------------------------------------------------

def test_a_separate_git_dir_named_dot_git_reports_the_work_tree(world):
    work, store = world.trees / "work", world.trees / "store" / ".git"
    work.mkdir()
    store.parent.mkdir()
    git(work, "init", "-q", f"--separate-git-dir={store}")
    sha = make_repo(work, {"x.md": BODY})
    (work / "x.md").unlink()
    row = world.row(world.add(work / "x.md", git_sha=sha))
    assert classed(row) == (V, R_BLOB) and row["found_repo"] == str(work)


def test_import_notices_are_flushed_when_a_runtime_import_raises(world, monkeypatch, capsys):
    mod = load_tool(world, monkeypatch, "inspect_raw_2474_notices")

    def broken(name):
        print("a held-back notice", file=sys.stderr)
        raise ImportError(name)

    monkeypatch.setattr(mod.owner_read, "import_runtime", broken)
    with pytest.raises(ImportError):
        mod.audit_evidence([], [], [])
    assert "a held-back notice" in capsys.readouterr().err
