"""Guard: every full-length commit hash written in a test file must resolve here.

This repository's history was rewritten from a private one, so a commit hash
copied from the old history does not exist in it. A test that pins such a hash
either fails (``git diff <hash>`` on a missing object) or, worse, silently
SKIPS because its own "is the base in this repo?" check answers no. Many of
those pins are short (7 to 8 character) constants, which a 40-character scan
alone cannot see; this test keeps the class from coming back.

What the guard sees: every 40-hex string anywhere in a scanned file, and every
column-0 module-level constant ``NAME = "<7 to 40 lowercase hex>"``
(double-quoted values only).

What it does NOT see: an inline ref (for example a short hash typed into a
``git show`` argument) other than the entries listed in INLINE_NOT_SCANNED, and
tag or branch names. A test that pins one of those can still fail or skip here
unnoticed.

Contract (each clause is a cell below, run against a scratch git repo):

  C1. A value resolves iff exactly one commit in ``git rev-list HEAD`` has a
      full hash that starts with it; a 40-hex string that resolves passes.
      The reachable list is read once per ``problems()`` call. A prefix shared
      by two or more reachable commits does not resolve.
  C2. One that does not resolve and is not in EXCEPTIONS fails, and the
      message names the file, the line number and the hash. Resolving means
      reachable from HEAD, not merely present in the object store, so one
      commit gives one verdict on every clone; a pin to a commit that is not
      an ancestor of HEAD (one that exists only on a release branch, say)
      does not resolve and is reported here, which is intended.
  C6. The scan also covers column-0 module-level constants of the shape
      ``NAME = "<7 to 40 lowercase hex>"`` (NAME matching ``_?[A-Z][A-Z0-9_]*``,
      optional trailing comment; double-quoted values only). The resolve check, C2's message and C3's
      stale detection apply to these too.
  C7. INLINE_NOT_SCANNED lists refs the scan cannot see by construction. The
      real-scan cell fails if a listed ref no longer occurs in its file, or now
      resolves (stale, same logic as C3).
  C3. A stale EXCEPTIONS entry fails: the (path, hash) pair no longer occurs in
      that file, or the hash now resolves. An exception that outlives its reason
      hides the next member of the class.
  C4. On a shallow clone the real-scan cell skips and says so: an object absent
      from a shallow clone proves nothing. ``problems()`` itself raises
      ``ScanError`` there ("shallow clone: the reachable history is partial"),
      never a verdict computed from a partial ``rev-list``.
  C5. The scanner's own failure raises and is never a pass: ``git`` not
      runnable, ``git ls-files`` returning no files for the scanned roots, or a
      tracked file that cannot be read, or ``git rev-list HEAD`` failing (no
      commit yet, not a repository). An empty scan set fails loudly.

Files are enumerated with ``git ls-files``, never from a hand-written list.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Directories scanned, as git pathspecs.
ROOTS = ("tests/", "src/forum/tests/")

# This file is excluded from the scan: its own literals ARE the table.
SELF = "tests/test_full_length_hashes_resolve.py"

# Word-bounded 40-character lowercase hex strings.
HASH_RE = re.compile(r"\b[0-9a-f]{40}\b")

# Column-0 module-level constant holding 7 to 40 lowercase hex characters.
CONST_RE = re.compile(r'^_?[A-Z][A-Z0-9_]* *= *"([0-9a-f]{7,40})" *(?:#.*)?$')

# (repo-relative path, hash) -> why this hash is allowed not to resolve.
EXCEPTIONS = {
    ("tests/test_a6_attempts_ledger_metricgate.py", "0123456789abcdef0123456789abcdef01234567"): (
        "synthetic build id in a fixture"
    ),
    ("tests/test_a6_metricgate_emitter_metricgate.py", "0123456789abcdef0123456789abcdef01234567"): (
        "synthetic build id in a fixture"
    ),
    ("tests/test_engram_state_5368.py", "0123456789abcdef"): (
        "a synthetic 16-hex temp-file suffix in a fixture, not a commit reference"
    ),
    ("tests/test_health_series.py", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"): (
        "deliberately fake value"
    ),
    ("tests/test_warm_briefing_erase_safety.py", "901f37ab095cc32aaffb3ddc6fc0f0d729dd5c70"): (
        "historical note in a comment; a hash from the project's private history, "
        "which this test does not resolve"
    ),
    ("tests/test_owner_launcher_3663.py", "cf86878b2fe5a17ea914aeb073744cfa4cf5ce85"): (
        "historical note in a comment; a hash from the project's private history, "
        "which this test does not resolve"
    ),
    ("tests/test_start_daemon_probe_branch_logging.py", "4ad008cc961e3d37a707179b7407f78f3f86548d"): (
        "historical note in a comment; a hash from the project's private history, "
        "which this test does not resolve"
    ),
    ("tests/test_s2_clause_check_4201.py", "d638538e"): (
        "a fixture seed for a synthetic sheet, not a commit reference"
    ),
    ("tests/test_s2_clause_sheet_live_store_4286.py", "0123456789abcdef"): (
        "a fixed 16-hex salt for fixtures, not a commit reference"
    ),
    ("tests/test_s2_clause_sheet_live_store_4286.py", "abc1234"): (
        "a fixture value for --build-commit, pinned into the golden hashes, not a commit reference"
    ),
    ("tests/test_s2_clause_sheet_4050.py", "d638538e"): (
        "a fixture seed for a synthetic sheet, not a commit reference"
    ),
    ("tests/test_s2_clause_sheet_4050.py", "0123456789abcdef"): (
        "a fixed 16-hex salt for fixtures, not a commit reference"
    ),
    ("tests/test_s2_clause_sheet_4050.py", "fedcba9876543210"): (
        "a fixed 16-hex salt for fixtures, not a commit reference"
    ),
    ("tests/test_same_batch_shadow_4390.py", "d10d33aa8babd0f2"): (
        "a rule fingerprint the test compares against a ledger field, not a commit reference"
    ),
    ("tests/test_start_daemon_probe_branch_logging.py", "0123abcd"): (
        "a synthetic surface key used as a fixture value, not a commit reference"
    ),
    ("tests/test_probe_mods_recall.py", "aaaaaaaa"): (
        "a synthetic turn-id prefix in a fixture, not a commit reference"
    ),
    ("tests/test_ws4_subagent_stratum.py", "aaaa1111"): (
        "a synthetic agent id in a fixture, not a commit reference"
    ),
    ("tests/test_ws4_subagent_stratum.py", "bbbb2222"): (
        "a synthetic agent id in a fixture, not a commit reference"
    ),
    ("tests/test_model_gate_fallback_log_5081.py", "a0123456789abcdef"): (
        "a synthetic agent id in a fixture, not a commit reference"
    ),
    ("tests/test_model_gate_fallback_log_5081.py", "20261209"): (
        "a fixed UTC day stamp (YYYYMMDD) for the day-file name, not a commit reference"
    ),
    ("tests/test_build_umask_reproducible_5117.py", "1700000000"): (
        "a reproducible-build epoch (SOURCE_DATE_EPOCH) fixture value, not a commit reference"
    ),
    ("tests/test_engramd_build_identity_5318.py", "20261218143804"): (
        "a build-stamp fixture (YYYYMMDDHHMMSS), not a commit reference"
    ),
    ("tests/test_engramd_build_identity_5318.py", "20261219000000"): (
        "a second build-stamp fixture, not a commit reference"
    ),
    ("tests/test_engramd_build_identity_5318.py", "1a2b3c4d"): (
        "a synthetic build_commit fixture, not a commit reference"
    ),
    ("tests/test_engramd_build_identity_5318.py", "9f8e7d6c"): (
        "a second synthetic build_commit fixture, not a commit reference"
    ),
}

# (repo-relative path, ref) -> why the scan cannot see this ref and it is a named skip.
INLINE_NOT_SCANNED = {
    ("tests/test_surface_owner_read_3821.py", "bc845fac"): (
        "from a branch that never reached this project's main history, no public "
        "commit exists, so that cell is a named skip"
    ),
}

GIT = "git"


class ScanError(RuntimeError):
    """The scanner itself failed. Never a pass."""


def _run_git(repo, *args):
    try:
        return subprocess.run(
            [GIT, "-C", str(repo), *args], capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise ScanError(f"git is not runnable: {exc}") from exc


def is_shallow(repo) -> bool:
    proc = _run_git(repo, "rev-parse", "--is-shallow-repository")
    if proc.returncode != 0:
        raise ScanError(f"git rev-parse --is-shallow-repository failed: {proc.stderr.strip()}")
    return proc.stdout.strip() == "true"


def tracked_files(repo) -> list[str]:
    proc = _run_git(repo, "ls-files", "-z", "--", *[f"{r}*.py" for r in ROOTS])
    if proc.returncode != 0:
        raise ScanError(f"git ls-files failed: {proc.stderr.strip()}")
    files = [p for p in proc.stdout.split("\0") if p and p != SELF]
    if not files:
        raise ScanError(f"git ls-files returned no files under {ROOTS}; an empty scan proves nothing")
    return files


def scan(repo, files) -> list[tuple[str, int, str]]:
    """Every (path, line number, hash) occurrence in ``files``."""
    found = []
    for rel in files:
        try:
            text = (Path(repo) / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ScanError(f"cannot read tracked file {rel}: {exc}") from exc
        for lineno, line in enumerate(text.splitlines(), 1):
            values = [m.group(0) for m in HASH_RE.finditer(line)]
            const = CONST_RE.match(line)
            if const and const.group(1) not in values:
                values.append(const.group(1))
            for value in values:
                found.append((rel, lineno, value))
    return found


def _file_text(repo, rel) -> str | None:
    """The text of ``rel``, or None when it is not there to read."""
    try:
        return (Path(repo) / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def reachable_commits(repo) -> list[str]:
    """Full hashes of every commit reachable from HEAD, read once."""
    proc = _run_git(repo, "rev-list", "HEAD")
    if proc.returncode != 0:
        raise ScanError(f"git rev-list HEAD failed: {proc.stderr.strip()}")
    return proc.stdout.split()


def _resolves_in(reachable, value) -> bool:
    """True iff exactly one hash in ``reachable`` starts with ``value``."""
    return bool(value) and sum(1 for h in reachable if h.startswith(value)) == 1


def problems(repo, exceptions, inline_not_scanned=None) -> list[str]:
    """Every violation, as a message. An empty list is a pass."""
    occurrences = scan(repo, tracked_files(repo))
    if is_shallow(repo):
        raise ScanError("shallow clone: the reachable history is partial")
    reachable = reachable_commits(repo)
    out = []
    for rel, lineno, h in occurrences:
        if (rel, h) in exceptions or _resolves_in(reachable, h):
            continue
        out.append(f"{rel}:{lineno}: {h} is not a unique prefix of a commit reachable from HEAD")
    present = {(rel, h) for rel, _, h in occurrences}
    for (rel, h), reason in exceptions.items():
        if (rel, h) not in present:
            out.append(f"stale EXCEPTIONS entry {rel} {h} ({reason}): no longer occurs in that file")
        elif _resolves_in(reachable, h):
            out.append(f"stale EXCEPTIONS entry {rel} {h} ({reason}): the hash now resolves")
    for (rel, ref), reason in (inline_not_scanned or {}).items():
        text = _file_text(repo, rel)
        if text is None or ref not in text:
            out.append(f"stale INLINE_NOT_SCANNED entry {rel} {ref} ({reason}): no longer occurs in that file")
        elif _resolves_in(reachable, ref):
            out.append(f"stale INLINE_NOT_SCANNED entry {rel} {ref} ({reason}): the ref now resolves")
    return out


# ---------------------------------------------------------------------------
# scratch-repo helpers
# ---------------------------------------------------------------------------

FAKE = "f" * 40
FAKE2 = "e" * 40


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _make_repo(tmp_path, files):
    """A scratch repo with one commit holding ``files`` ({relpath: text}); returns (path, sha)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c1")
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return repo, sha


class TestC1Resolving:
    def test_resolving_hash_passes(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        (repo / "tests/test_b.py").write_text(f'PIN = "{sha}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        assert problems(repo, {}) == []

    def test_non_commit_object_does_not_count_as_resolving(self, tmp_path):
        # A blob hash exists as an object but is not a commit; the guard asks for a commit.
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        blob = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD:tests/test_a.py"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        (repo / "tests/test_b.py").write_text(f'PIN = "{blob}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        assert len(problems(repo, {})) == 1


class TestC2Unresolved:
    def test_unresolved_hash_fails_naming_file_line_and_hash(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": f'# one\n\nPIN = "{FAKE}"\n'})
        msgs = problems(repo, {})
        assert len(msgs) == 1
        assert "tests/test_a.py:3" in msgs[0]
        assert FAKE in msgs[0]

    def test_src_forum_tests_root_is_scanned(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"src/forum/tests/test_f.py": f'PIN = "{FAKE}"\n'})
        msgs = problems(repo, {})
        assert len(msgs) == 1 and "src/forum/tests/test_f.py:1" in msgs[0]

    def test_excepted_pair_is_allowed(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": f'PIN = "{FAKE}"\n'})
        assert problems(repo, {("tests/test_a.py", FAKE): "fixture"}) == []

    def test_exception_is_per_file_and_per_hash(self, tmp_path):
        repo, _ = _make_repo(
            tmp_path,
            {"tests/test_a.py": f'PIN = "{FAKE}"\n', "tests/test_b.py": f'PIN = "{FAKE}"\nQ = "{FAKE2}"\n'},
        )
        msgs = problems(repo, {("tests/test_a.py", FAKE): "fixture"})
        assert len(msgs) == 2
        assert any("tests/test_b.py:1" in m and FAKE in m for m in msgs)
        assert any("tests/test_b.py:2" in m and FAKE2 in m for m in msgs)

    def test_only_word_bounded_40_hex_matches(self, tmp_path):
        text = f'A = ["{"a" * 39}"]\nB = ["{"a" * 41}"]\nC = ["{"A" * 40}"]\n'
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": text})
        assert problems(repo, {}) == []

    def test_this_file_is_excluded_from_the_scan(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {SELF: f'PIN = "{FAKE}"\n', "tests/test_a.py": "X = 1\n"})
        assert problems(repo, {}) == []


class TestC3StaleExceptions:
    def test_exception_whose_hash_left_the_file_fails(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        msgs = problems(repo, {("tests/test_a.py", FAKE): "gone"})
        assert len(msgs) == 1 and "stale" in msgs[0] and FAKE in msgs[0]

    def test_exception_for_a_file_that_is_gone_fails(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        msgs = problems(repo, {("tests/test_nope.py", FAKE): "gone"})
        assert len(msgs) == 1 and "stale" in msgs[0]

    def test_exception_whose_hash_now_resolves_fails(self, tmp_path):
        repo, sha = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (repo / "tests/test_b.py").write_text(f'PIN = "{sha}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        msgs = problems(repo, {("tests/test_b.py", sha): "was private"})
        assert len(msgs) == 1 and "stale" in msgs[0] and "now resolves" in msgs[0]


class TestC6ModuleLevelConstants:
    def test_short_constant_that_does_not_resolve_fails_naming_file_line_and_value(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": '# one\n\nBASE_REF = "abcdef12"\n'})
        msgs = problems(repo, {})
        assert len(msgs) == 1
        assert "tests/test_a.py:3" in msgs[0] and "abcdef12" in msgs[0]

    def test_short_constant_that_resolves_passes(self, tmp_path):
        repo, sha = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (repo / "tests/test_b.py").write_text(f'_BASE = "{sha[:8]}"  # the first commit\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        assert problems(repo, {}) == []

    def test_seven_and_forty_hex_bounds_are_in_six_and_forty_one_are_out(self, tmp_path):
        text = (
            f'A = "{"a" * 7}"\n'  # in: 7
            f'B = "{"a" * 6}"\n'  # out
            f'C = "{"a" * 41}"\n'  # out
        )
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": text})
        msgs = problems(repo, {})
        assert len(msgs) == 1 and "tests/test_a.py:1" in msgs[0]

    def test_shape_is_column_zero_upper_name_lower_hex_only(self, tmp_path):
        text = (
            '    INDENTED = "abcdef12"\n'
            'lower_name = "abcdef12"\n'
            'UPPER_HEX = "ABCDEF12"\n'
            'NOT_HEX = "abcdefgh"\n'
            'CALL = f("abcdef12")\n'
        )
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": text})
        assert problems(repo, {}) == []

    def test_underscore_prefixed_name_and_trailing_comment_are_scanned(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": '_BASE_2 = "abcdef12"  # cut from dev\n'})
        msgs = problems(repo, {})
        assert len(msgs) == 1 and "abcdef12" in msgs[0]

    def test_a_full_length_constant_is_reported_once(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": f'PIN = "{FAKE}"\n'})
        assert len(problems(repo, {})) == 1

    def test_short_constant_exception_is_allowed_and_goes_stale(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": 'SEED = "abcdef12"\n'})
        assert problems(repo, {("tests/test_a.py", "abcdef12"): "a seed"}) == []
        msgs = problems(
            repo,
            {("tests/test_a.py", "abcdef12"): "a seed", ("tests/test_a.py", "12345678"): "gone"},
        )
        assert len(msgs) == 1 and "stale" in msgs[0] and "12345678" in msgs[0]

    def test_short_constant_exception_whose_value_now_resolves_fails(self, tmp_path):
        repo, sha = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (repo / "tests/test_b.py").write_text(f'BASE = "{sha[:8]}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        msgs = problems(repo, {("tests/test_b.py", sha[:8]): "was private"})
        assert len(msgs) == 1 and "stale" in msgs[0] and "now resolves" in msgs[0]


class TestC7InlineNotScanned:
    def test_listed_inline_ref_that_is_present_and_unresolved_passes(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": 'r = run(["git", "show", "abcdef12:x"])\n'})
        assert problems(repo, {}, {("tests/test_a.py", "abcdef12"): "a private branch"}) == []

    def test_entry_whose_ref_left_the_file_fails(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        msgs = problems(repo, {}, {("tests/test_a.py", "abcdef12"): "a private branch"})
        assert len(msgs) == 1 and "stale" in msgs[0] and "INLINE_NOT_SCANNED" in msgs[0]
        assert "no longer occurs" in msgs[0]

    def test_entry_whose_ref_now_resolves_fails(self, tmp_path):
        repo, sha = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (repo / "tests/test_b.py").write_text(f'r = run(["git", "show", "{sha[:8]}:x"])\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c2")
        msgs = problems(repo, {}, {("tests/test_b.py", sha[:8]): "was private"})
        assert len(msgs) == 1 and "stale" in msgs[0] and "now resolves" in msgs[0]

    def test_an_inline_ref_is_not_scanned_unless_listed(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": 'r = run(["git", "show", "abcdef12:x"])\n'})
        assert problems(repo, {}) == []


class TestRealTables:
    def test_the_inline_table_names_the_one_known_cell(self):
        assert set(INLINE_NOT_SCANNED) == {("tests/test_surface_owner_read_3821.py", "bc845fac")}


class TestC4Shallow:
    def test_shallow_clone_is_detected(self, tmp_path):
        src, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (src / "tests/test_a.py").write_text("X = 2\n")
        _git(src, "commit", "-aq", "-m", "c2")
        clone = tmp_path / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{src}", str(clone)],
            check=True,
            capture_output=True,
        )
        assert is_shallow(clone) is True
        assert is_shallow(src) is False


class TestC5ScannerFailureRaises:
    def test_git_not_runnable_raises(self, tmp_path, monkeypatch):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        monkeypatch.setattr(sys.modules[__name__], "GIT", "git-does-not-exist-xyz")
        with pytest.raises(ScanError, match="not runnable"):
            problems(repo, {})

    def test_empty_scan_set_raises(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"docs/readme.md": "hi\n"})
        with pytest.raises(ScanError, match="no files"):
            problems(repo, {})

    def test_only_self_tracked_is_an_empty_scan_and_raises(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {SELF: "X = 1\n"})
        with pytest.raises(ScanError, match="no files"):
            problems(repo, {})

    def test_unreadable_tracked_file_raises(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n", "tests/test_b.py": "Y = 1\n"})
        (repo / "tests/test_b.py").unlink()  # still tracked, no longer readable
        with pytest.raises(ScanError, match="cannot read"):
            problems(repo, {})

    def test_non_repo_raises(self, tmp_path):
        with pytest.raises(ScanError):
            problems(tmp_path, {})


def _unreachable_commit_repo(tmp_path, files_for):
    """A scratch repo holding a commit that HEAD cannot reach, and one main-line commit.

    The unreachable commit is a real object made with ``git commit-tree`` and no ref, created
    first so its hash can be written into the files of the main-line commit.
    ``files_for(sha)`` returns {relpath: text}. Returns (path, sha of the unreachable commit).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    tree = subprocess.run(
        ["git", "-C", str(repo), "write-tree"], capture_output=True, text=True, check=True
    ).stdout.strip()
    sha = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit-tree", tree, "-m", "orphan"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    for rel, text in files_for(sha).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main")
    return repo, sha


class TestReachability:
    """R1-R3: a value resolves iff exactly one commit reachable from HEAD starts with it."""

    def test_exception_whose_hash_is_an_unreachable_object_is_not_stale(self, tmp_path):
        # The 5046 closing cell: the object exists in the store, HEAD cannot reach it, so the
        # exception is still needed and the verdict matches a clone that never held the object.
        repo, sha = _unreachable_commit_repo(tmp_path, lambda s: {"tests/test_a.py": f'PIN = "{s}"\n'})
        kind = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-t", sha], capture_output=True, text=True
        ).stdout.strip()
        assert kind == "commit"  # the object is really in the store
        assert problems(repo, {("tests/test_a.py", sha): "private history"}) == []

    def test_pin_to_an_unreachable_commit_is_reported(self, tmp_path):
        repo, sha = _unreachable_commit_repo(tmp_path, lambda s: {"tests/test_a.py": f'# one\nPIN = "{s}"\n'})
        msgs = problems(repo, {})
        assert len(msgs) == 1
        assert "tests/test_a.py:2" in msgs[0] and sha in msgs[0]

    def test_inline_entry_whose_ref_is_an_unreachable_commit_is_not_stale(self, tmp_path):
        repo, sha = _unreachable_commit_repo(
            tmp_path, lambda s: {"tests/test_a.py": f'r = run(["git", "show", "{s[:8]}:x"])\n'}
        )
        assert problems(repo, {}, {("tests/test_a.py", sha[:8]): "a private branch"}) == []

    def test_pin_on_another_branch_is_unreachable(self, tmp_path):
        repo, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        _git(repo, "checkout", "-q", "-b", "other")
        (repo / "tests/test_a.py").write_text("X = 2\n")
        _git(repo, "commit", "-aq", "-m", "on other")
        other = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        _git(repo, "checkout", "-q", "-")
        (repo / "tests/test_b.py").write_text(f'PIN = "{other}"\n')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "pin")
        assert len(problems(repo, {})) == 1

    def test_helper_unique_prefix_and_full_hash_resolve(self):
        reachable = ["abc1230" + "0" * 33, "abc4560" + "0" * 33, "def7890" + "0" * 33]
        assert _resolves_in(reachable, "def7890") is True
        assert _resolves_in(reachable, "abc1230" + "0" * 33) is True

    def test_helper_prefix_shared_by_two_reachable_commits_does_not_resolve(self):
        reachable = ["abc1230" + "0" * 33, "abc4560" + "0" * 33]
        assert _resolves_in(reachable, "abc") is False
        assert _resolves_in(reachable, "abc1230") is True

    def test_helper_value_matching_nothing_does_not_resolve(self):
        assert _resolves_in(["abc1230" + "0" * 33], "fffffff") is False
        assert _resolves_in([], "abc1230") is False


class TestR4R5ReachableListFailures:
    def test_shallow_clone_raises_naming_the_shallow_state(self, tmp_path):
        src, _ = _make_repo(tmp_path, {"tests/test_a.py": "X = 1\n"})
        (src / "tests/test_a.py").write_text("X = 2\n")
        _git(src, "commit", "-aq", "-m", "c2")
        clone = tmp_path / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{src}", str(clone)],
            check=True,
            capture_output=True,
        )
        with pytest.raises(ScanError, match="shallow clone"):
            problems(clone, {})

    def test_repo_with_no_commit_raises(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        (repo / "tests").mkdir()
        (repo / "tests/test_a.py").write_text("X = 1\n")
        _git(repo, "add", "-A")
        with pytest.raises(ScanError, match="rev-list"):
            problems(repo, {})


# ---------------------------------------------------------------------------
# the real scan, over this repository
# ---------------------------------------------------------------------------


def test_every_full_length_hash_in_this_repos_tests_resolves():
    if is_shallow(REPO):
        pytest.skip("shallow clone: an object absent here proves nothing about the full history")
    msgs = problems(REPO, EXCEPTIONS, INLINE_NOT_SCANNED)
    assert not msgs, "\n".join(msgs)
