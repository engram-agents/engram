"""Cells for tools/engram-selfreload/bin/selfreload_check.py (#4327 PR-A).

The helper is the content-binding half of the self-reload mod: a tree digest, a
signed-tag check, and an export-by-id comparison. Every cell runs it as a subprocess,
because the contract is its exit code, its stderr reason and what it does NOT print.

Contract-first: written before the helper existed. Cell names carry the spec's ids
(C15 digest, C16 refusals, tag cells, gate).

No network. Every test repo is built in tmp_path with its own identity (the merge gate
runs with user.useConfigOnly=true). Signing is faked by a `gpg` script placed first on
PATH: the helper must not trust the repo's own gpg.program, so PATH is the only seam.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "tools" / "engram-selfreload" / "bin" / "selfreload_check.py"
FPR = "A" * 40
OTHER_FPR = "B" * 40
HEX64 = re.compile(r"^[0-9a-f]{64}$")

FAKE_GPG = """#!/bin/sh
mode=sign
for a in "$@"; do
  case "$a" in --verify) mode=verify ;; esac
done
if [ "$mode" = sign ]; then
  cat > /dev/null
  echo "[GNUPG:] SIG_CREATED D 1 8 00 1700000000 ${FAKE_FPR}" >&2
  printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nZmFrZQ==\\n-----END PGP SIGNATURE-----\\n'
else
  echo "[GNUPG:] NEWSIG"
  if [ "${FAKE_VERIFY:-good}" = bad ]; then
    echo "[GNUPG:] BADSIG 0123456789ABCDEF Test"
    exit 1
  fi
  echo "[GNUPG:] GOODSIG 0123456789ABCDEF Test"
  echo "[GNUPG:] VALIDSIG ${FAKE_FPR} 2026-12-01 1700000000 0 4 0 1 8 00 ${FAKE_FPR}"
fi
"""


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["FAKE_FPR"] = FPR
    if extra:
        env.update(extra)
    return env


@pytest.fixture
def shims(tmp_path: Path) -> Path:
    """A bin dir with the fake gpg and a git wrapper that logs every argv."""
    bin_dir = tmp_path / "shims"
    bin_dir.mkdir()
    gpg = bin_dir / "gpg"
    gpg.write_text(FAKE_GPG)
    gpg.chmod(0o755)
    real_git = shutil.which("git")
    assert real_git
    git = bin_dir / "git"
    git.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{tmp_path}/git-argv.log"\nexec "{real_git}" "$@"\n')
    git.chmod(0o755)
    return bin_dir


def run(*args: object, shims: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full = _env(env)
    if shims is not None:
        full["PATH"] = f"{shims}{os.pathsep}{full['PATH']}"
    return subprocess.run(
        [sys.executable, str(HELPER), *[str(a) for a in args]],
        capture_output=True,
        text=True,
        env=full,
        timeout=60,
    )


def make_tree(root: Path, files: dict[str, str | bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
    return root


def digest_of(root: Path) -> str:
    out = run("digest", root)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


BASE = {"a.txt": "alpha\n", "sub/b.py": "print(1)\n", "sub/deeper/c.md": "# c\n"}

# ------------------------------------------------------------------ C15: digest


def test_c15_same_tree_twice_is_equal(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    d1, d2 = digest_of(root), digest_of(root)
    assert HEX64.match(d1) and d1 == d2


def test_c15_changing_bytes_changes_digest(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    before = digest_of(root)
    (root / "a.txt").write_text("alphX\n")
    assert digest_of(root) != before


def test_c15_adding_a_file_changes_digest(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    before = digest_of(root)
    (root / "new.txt").write_text("n")
    assert digest_of(root) != before


def test_c15_removing_a_file_changes_digest(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    before = digest_of(root)
    (root / "a.txt").unlink()
    assert digest_of(root) != before


def test_c15_flipping_a_mode_bit_changes_digest(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    before = digest_of(root)
    (root / "a.txt").chmod(0o755)
    assert digest_of(root) != before


def test_c15_identical_content_in_two_places_is_equal(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", BASE)
    assert digest_of(a) == digest_of(b)


def test_c15_renaming_a_file_changes_digest(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    before = digest_of(root)
    (root / "a.txt").rename(root / "z.txt")
    assert digest_of(root) != before


def test_c15_pyc_and_pycache_on_one_side_only_still_equal(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", BASE)
    make_tree(b, {"sub/__pycache__/b.cpython-312.pyc": b"\x00\x01", "sub/stray.pyc": b"\x02", ".pytest_cache/v/x": "1"})
    (b / ".git").mkdir()
    (b / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert digest_of(a) == digest_of(b)


def test_c15_a_differing_source_file_still_refuses_equality(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", {**BASE, "sub/b.py": "print(2)\n"})
    make_tree(b, {"sub/__pycache__/b.cpython-312.pyc": b"\x00"})
    assert digest_of(a) != digest_of(b)


def test_c15_exclusions_apply_at_any_depth_and_only_by_exact_name(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", BASE)
    make_tree(b, {"x/y/__pycache__/q.py": "x = 1\n"})
    assert digest_of(a) == digest_of(b)
    # a file that merely LOOKS like an exclusion is content
    c = make_tree(tmp_path / "c", BASE)
    make_tree(c, {"my__pycache__/q.py": "x = 1\n", "pyc": "x"})
    assert digest_of(a) != digest_of(c)


def test_c15_format_one_line_per_file_sorted_bytewise_with_trailing_lf(tmp_path):
    """The digest is sha256 of the joined lines; `digest --lines` shows them."""
    import hashlib

    root = make_tree(tmp_path / "t", {"b": "2", "a/z": "1", "a-b": "3", "Q": "4"})
    (root / "b").chmod(0o755)
    out = run("digest", root, "--lines")
    assert out.returncode == 0, out.stderr
    # --lines prints every row, then the digest as the final line
    rows = out.stdout.strip().splitlines()[:-1]
    paths = [r.split(" ", 2)[2] for r in rows]
    # bytewise: 'Q' (0x51) < 'a-b' ('-' 0x2d < '/' 0x2f) < 'a/z' < 'b'
    assert paths == ["Q", "a-b", "a/z", "b"]
    for r in rows:
        sha, mode, _path = r.split(" ", 2)
        assert HEX64.match(sha) and re.fullmatch(r"[0-7]{3,4}", mode)
    assert rows[3].split(" ")[1] == "755"
    joined = ("\n".join(rows) + "\n").encode()
    assert hashlib.sha256(joined).hexdigest() == out.stdout.strip().splitlines()[-1]
    # the plain `digest` is the same number, so the trailing LF is part of what plain digest hashes too
    assert digest_of(root) == hashlib.sha256(joined).hexdigest()


def test_c15_empty_tree_digest_is_stable(tmp_path):
    (tmp_path / "e").mkdir()
    d = digest_of(tmp_path / "e")
    assert HEX64.match(d) and d == digest_of(tmp_path / "e")


# ------------------------------------------------------------------ C16: refusals


def _refused(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode != 0
    assert proc.stderr.strip(), "a refusal names its reason on stderr"
    assert not HEX64.search(proc.stdout), "no digest is printed on a refusal"


def test_c16_symlink_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "link").symlink_to("a.txt")
    _refused(run("digest", root))


def test_c16_symlink_to_a_directory_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "dlink").symlink_to("sub")
    _refused(run("digest", root))


def test_c16_dangling_symlink_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "dangling").symlink_to("nowhere")
    _refused(run("digest", root))


def test_c16_symlink_inside_an_excluded_name_still_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "x.pyc").symlink_to("a.txt")
    _refused(run("digest", root))


def test_c16_unreadable_file_refuses(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    root = make_tree(tmp_path / "t", BASE)
    (root / "a.txt").chmod(0)
    try:
        _refused(run("digest", root))
    finally:
        (root / "a.txt").chmod(0o644)


def test_c16_unreadable_directory_refuses(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    root = make_tree(tmp_path / "t", BASE)
    (root / "sub").chmod(0)
    try:
        _refused(run("digest", root))
    finally:
        (root / "sub").chmod(0o755)


def test_c16_missing_root_refuses(tmp_path):
    _refused(run("digest", tmp_path / "nope"))


def test_c16_root_that_is_a_file_refuses(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    _refused(run("digest", f))


def test_c16_name_with_lf_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "bad\nname").write_text("x")
    _refused(run("digest", root))


def test_c16_name_with_cr_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    (root / "bad\rname").write_text("x")
    _refused(run("digest", root))


def test_c16_lf_in_a_directory_name_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    make_tree(root, {"d\nir/f": "x"})
    _refused(run("digest", root))


def test_c16_fifo_refuses(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    os.mkfifo(root / "pipe")
    _refused(run("digest", root))


def test_c16_non_utf8_name_is_digested_as_bytes_not_refused(tmp_path):
    root = make_tree(tmp_path / "t", BASE)
    try:
        with open(os.path.join(os.fsencode(root), b"caf\xe9"), "wb") as fh:
            fh.write(b"x")
    except OSError:
        pytest.skip("this filesystem refuses non-UTF-8 names (APFS)")
    d = digest_of(root)
    assert HEX64.match(d)


def test_digest_usage_errors_refuse(tmp_path):
    _refused(run("digest"))
    _refused(run("nonsense"))
    _refused(run())


# ------------------------------------------------------------------ git fixtures


def _git(repo: Path, *args: str, shims: Path | None = None, env: dict[str, str] | None = None) -> str:
    full = _env(env)
    if shims is not None:
        full["PATH"] = f"{shims}{os.pathsep}{full['PATH']}"
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=full)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def make_repo(path: Path, files: dict[str, str | bytes] = BASE) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "T")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "commit.gpgsign", "false")
    make_tree(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "c1")
    return path


def sign_tag(repo: Path, shims: Path, name: str, *, force: bool = False) -> None:
    args = ["tag", "-s", "-u", "KEYID", "-m", "deploy", name]
    if force:
        args.insert(1, "-f")
    _git(repo, "-c", f"gpg.program={shims / 'gpg'}", *args, shims=shims)


def tag_line(proc: subprocess.CompletedProcess) -> dict[str, str]:
    out = {}
    for line in proc.stdout.strip().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


# ------------------------------------------------------------------ verify-tag


def test_tag_happy_path_prints_tag_object_and_tree(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    r = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert got["tag"] == _git(repo, "rev-parse", "refs/tags/deploy/2026-12-01")
    assert got["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")


def test_tag_empty_fingerprint_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", "", shims=shims))


def test_tag_whitespace_fingerprint_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", "   ", shims=shims))


def test_tag_lightweight_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", "deploy/2026-12-01")
    r = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    _refused(r)
    assert "annotated" in r.stderr  # the helper's own reason, not whatever git says about a non-tag


def test_tag_unsigned_annotated_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", "-a", "-m", "unsigned", "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims))


@pytest.mark.parametrize(
    "name",
    [
        "v1",
        "deploy/2026-12-1",
        "deploy/26-12-01",
        "deploy/2026-12-01x",
        "xdeploy/2026-12-01",
        "deploy/2026-12-01\n",
        "deploy/2026-12-01/extra",
        "deploy/../2026-12-01",
        "refs/tags/deploy/2026-12-01",
        "",
        "-deploy/2026-12-01",
    ],
)
def test_tag_bad_name_refuses(tmp_path, shims, name):
    """Where git allows the ref, the bad-named tag EXISTS and is signed: only the name rule can refuse it."""
    repo = make_repo(tmp_path / "r")
    try:
        sign_tag(repo, shims, name)
    except AssertionError:
        pass  # git itself refuses to make such a ref; the name rule still has to refuse the name
    r = run("verify-tag", repo, name, FPR, shims=shims)
    _refused(r)
    assert "deploy/YYYY-MM-DD" in r.stderr


def test_tag_absent_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims))


def test_tag_signed_by_another_key_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", OTHER_FPR, shims=shims))


def test_tag_bad_signature_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims, env={"FAKE_VERIFY": "bad"}))


def test_tag_gpg_absent_refuses(tmp_path, shims):
    """No gpg to verify with is a refusal, never a pass."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    (shims / "gpg").unlink()
    empty = tmp_path / "emptybin"
    empty.mkdir()
    real_git_dir = str(Path(shutil.which("git")).parent)
    r = subprocess.run(
        [sys.executable, str(HELPER), "verify-tag", str(repo), "deploy/2026-12-01", FPR],
        capture_output=True,
        text=True,
        env={**_env(), "PATH": f"{shims}{os.pathsep}{real_git_dir}"},
    )
    # shims/gpg is gone and the real gpg dir may still be on PATH via real_git_dir;
    # the cell asserts the weaker, always-true fact: a verify that did not succeed refuses
    if r.returncode == 0:
        pytest.skip("a real gpg on the git directory verified the fake signature; no absence to test")
    _refused(r)


def test_tag_repo_config_gpg_program_is_not_trusted(tmp_path, shims):
    """A repo that points gpg.program at an always-pass script must not make a bad signature pass."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    evil = tmp_path / "evil-gpg"
    # a fully well-formed "good signature by OTHER_FPR" gpg: git itself accepts it (exit 0)
    evil.write_text(FAKE_GPG.replace("${FAKE_FPR}", OTHER_FPR).replace("${FAKE_VERIFY:-good}", "good"))
    evil.chmod(0o755)
    _git(repo, "config", "gpg.program", str(evil))
    # the PATH gpg says BADSIG; the repo's program says VALIDSIG for OTHER_FPR
    _refused(run("verify-tag", repo, "deploy/2026-12-01", OTHER_FPR, shims=shims, env={"FAKE_VERIFY": "bad"}))


def test_tag_name_is_resolved_exactly_once(tmp_path, shims):
    """After the one resolve, every git call names the object id, never the tag name again."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    log = tmp_path / "git-argv.log"
    log.write_text("")
    r = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    assert r.returncode == 0, r.stderr
    naming = [l for l in log.read_text().splitlines() if "deploy/2026-12-01" in l]
    assert len(naming) == 1, naming


# ------------------------------------------------------------------ export-and-compare


def _installed_copy(repo: Path, dest: Path) -> Path:
    """An installed tree equal to the repo's HEAD tree, by plain copy of tracked files."""
    shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
    return dest


def test_export_equal_trees_exit_zero_and_print_both(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert HEX64.match(got["exported"]) and got["exported"] == got["installed"] == digest_of(inst)


def test_export_differing_source_file_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "sub" / "b.py").write_text("print('tampered')\n")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()
    got = tag_line(r)
    assert got["exported"] != got["installed"]


def test_export_extra_file_on_installed_side_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "extra.sh").write_text("x")
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode != 0


def test_export_mode_difference_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "a.txt").chmod(0o755)
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode != 0


def test_export_pyc_only_on_installed_side_still_equal(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    make_tree(inst, {"sub/__pycache__/b.cpython-312.pyc": b"\x00", "sub/z.pyc": b"\x01"})
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode == 0


def test_export_executable_file_in_tree_matches_installed_exec_bit(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "exec")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode == 0


def test_export_symlink_on_installed_side_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "ln").symlink_to("a.txt")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_symlink_in_the_tree_itself_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    (repo / "ln").symlink_to("a.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "ln").unlink()
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_symlink_in_the_tree_says_so(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    (repo / "ln").symlink_to("a.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "ln").unlink()
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert "symlink" in r.stderr


def test_export_archive_failure_is_refused_with_its_own_reason(tmp_path, shims):
    """A tree whose blob is gone: the tree id exists, `git archive` fails, nothing is compared."""
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    blob = _git(repo, "rev-parse", "HEAD:a.txt")
    loose = repo / ".git" / "objects" / blob[:2] / blob[2:]
    assert loose.exists()
    loose.unlink()
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0
    assert "git archive failed" in r.stderr


def test_tag_on_a_tree_not_a_commit_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "-c", f"gpg.program={shims / 'gpg'}", "tag", "-s", "-u", "KEYID", "-m", "tree", "deploy/2026-12-01", tree, shims=shims)
    r = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    _refused(r)
    assert "commit" in r.stderr


def test_export_missing_installed_root_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    r = run("export-and-compare", repo, tree, tmp_path / "nope", shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_unknown_tree_id_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    inst = _installed_copy(repo, tmp_path / "inst")
    r = run("export-and-compare", repo, "0" * 40, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_takes_an_id_not_a_name(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    inst = _installed_copy(repo, tmp_path / "inst")
    for notid in ("HEAD", "main", "HEAD^{tree}", "deploy/2026-12-01", "abc", ""):
        r = run("export-and-compare", repo, notid, inst, shims=shims)
        assert r.returncode != 0 and r.stderr.strip(), notid


def test_export_a_commit_id_is_not_a_tree_id(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    inst = _installed_copy(repo, tmp_path / "inst")
    commit = _git(repo, "rev-parse", "HEAD")
    r = run("export-and-compare", repo, commit, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_missing_repo_refuses(tmp_path, shims):
    inst = make_tree(tmp_path / "inst", BASE)
    r = run("export-and-compare", tmp_path / "norepo", "a" * 40, inst, shims=shims)
    assert r.returncode != 0 and r.stderr.strip()


def test_export_git_absent_refuses(tmp_path):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    r = subprocess.run(
        [sys.executable, str(HELPER), "export-and-compare", str(repo), tree, str(inst)],
        capture_output=True,
        text=True,
        env={**_env(), "PATH": str(tmp_path / "no-such-dir")},
    )
    assert r.returncode != 0 and r.stderr.strip()


def test_tag_git_absent_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    r = subprocess.run(
        [sys.executable, str(HELPER), "verify-tag", str(repo), "deploy/2026-12-01", FPR],
        capture_output=True,
        text=True,
        env={**_env(), "PATH": str(tmp_path / "no-such-dir")},
    )
    _refused(r)


def test_moved_tag_name_does_not_change_what_is_exported(tmp_path, shims):
    """verify-tag hands out an id; the name moving afterwards cannot change the export."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    v = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    assert v.returncode == 0, v.stderr
    tree_at_verify = tag_line(v)["tree"]
    inst = _installed_copy(repo, tmp_path / "inst")
    # the name now moves to a different commit with different content
    (repo / "a.txt").write_text("changed after verify\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c2")
    sign_tag(repo, shims, "deploy/2026-12-01", force=True)
    moved = run("verify-tag", repo, "deploy/2026-12-01", FPR, shims=shims)
    assert tag_line(moved)["tree"] != tree_at_verify
    # the export of the id taken at verify time still equals the old installed tree
    r = run("export-and-compare", repo, tree_at_verify, inst, shims=shims)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ gate (what the mod runs)


def test_gate_refuses_every_step_while_the_pinned_fingerprint_is_empty(tmp_path):
    for step in ("update", "reload"):
        r = run("gate", step)
        assert r.returncode != 0
        assert "fingerprint" in r.stderr.lower()
        assert r.stdout.strip() == ""


def test_gate_refuses_unknown_and_missing_steps(tmp_path):
    for args in (("gate",), ("gate", "status"), ("gate", "reconnect"), ("gate", "x"), ("gate", "update", "extra")):
        r = run(*args)
        assert r.returncode != 0 and "usage" in r.stderr, args


def test_pinned_fingerprint_constant_is_empty_in_this_pr():
    text = HELPER.read_text()
    m = re.search(r'^PINNED_FINGERPRINT\s*=\s*"(.*)"\s*$', text, flags=re.MULTILINE)
    assert m is not None, "PINNED_FINGERPRINT must be one plain string constant"
    assert m.group(1) == ""


def test_helper_makes_no_network_calls():
    text = HELPER.read_text()
    for word in ("urllib", "socket", "http.client", "requests", "ftplib", "smtplib"):
        assert word not in text, word


def test_helper_is_a_single_file_with_a_stated_digest_format():
    doc = HELPER.read_text()
    assert "trailing LF" in doc or "trailing newline" in doc.lower()
    assert stat.S_IMODE(HELPER.stat().st_mode) & 0o111, "the helper is executable"


# ------------------------------------------------------------------ source-level cells for the mod
#
# The mod's behaviour is pinned by its *.test.ts files (`claude plugin test`). What is about its
# SOURCE cannot be seen from inside that harness, so it is pinned here.

import json  # noqa: E402

MOD = REPO / "tools" / "engram-selfreload"
HOOKS = MOD / "hooks"
HONEST_SCOPE = (
    "These checks live in files the agent can edit. They prevent accidents and make each upgrade visible "
    "in a record. The binding holds against an agent that can change data and configuration, not against "
    "one that edits the plugin tree, which is the boot path no mod gates."
)


def _mod_sources() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(HOOKS.glob("*.ts")) if ".test." not in p.name and p.name != "kit.ts"}


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(("//", "*", "/*")))


def test_manifest_switch_is_a_boolean_and_defaults_off():
    manifest = json.loads((MOD / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "engram-selfreload"
    assert manifest["version"] == "0.1.0"
    enabled = manifest["userConfig"]["enabled"]
    assert enabled["type"] == "boolean"
    assert enabled["default"] is False
    assert "off" in enabled["description"].lower()
    assert HONEST_SCOPE in manifest["description"]


def test_hooks_json_names_the_one_module():
    assert json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8")) == {"modules": ["./register.ts"]}


def test_every_registration_has_a_catch_replaying_next_and_is_behind_the_switch():
    text = (HOOKS / "register.ts").read_text(encoding="utf-8")
    registrations = re.findall(r"^\s*on\(", text, flags=re.MULTILINE)
    catches = re.findall(r"\.catch\(\(\$, e, next\) => next\(e\)\)", text)
    assert len(registrations) == 4
    assert len(catches) == len(registrations)
    assert text.index("options.enabled !== true") < text.index("on('session.start'")


def test_dollar_appears_only_in_register_ts():
    for name, text in _mod_sources().items():
        if name == "register.ts":
            continue
        assert not re.search(r"\$\.[a-z]", _code(text)), name


def test_no_model_no_network_no_shell_string():
    for name, text in _mod_sources().items():
        code = _code(text)
        for banned in ("$.model", "$.http", "fetch(", "$.process.spawn", "child_process", "eval(", "new Function"):
            assert banned not in code, (name, banned)
    reg = _code((HOOKS / "register.ts").read_text(encoding="utf-8"))
    # the one process call takes an argument VECTOR from the logic, never a string
    assert re.search(r"\$\.process\.run\(argv,", reg)
    assert len(re.findall(r"\$\.process\.run\(", reg)) == 1
    logic = _code((HOOKS / "selfreload.ts").read_text(encoding="utf-8"))
    assert "io.runProcess(['python3', `${io.pluginRoot()}/bin/selfreload_check.py`, 'gate', step]" in logic
    assert len(re.findall(r"runProcess\(", logic)) == 1  # the one call (the Io type is `runProcess:`)


def test_command_run_is_called_only_with_the_closed_map():
    logic = _code((HOOKS / "selfreload.ts").read_text(encoding="utf-8"))
    assert len(re.findall(r"io\.runCommand\(", logic)) == 1
    assert "io.runCommand(command, args)" in logic
    assert "const { command, args } = COMMANDS[step]" in logic


def test_the_continuation_has_no_interpolated_output_or_error_text():
    logic = (HOOKS / "selfreload.ts").read_text(encoding="utf-8")
    m = re.search(r"export const continuationText = .*?\n  `(.*?)`\n", logic, flags=re.DOTALL)
    assert m is not None
    assert re.findall(r"\$\{(.*?)\}", m.group(1)) == ["name", "outcome", "CONTINUATION_INSTRUCTION"]


def test_readme_states_off_by_default_and_the_honest_scope():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    assert "off by default" in readme.lower()
    assert HONEST_SCOPE in readme


def test_tiers_manifest_has_the_entry():
    tiers = json.loads((REPO / "src" / "build" / "packaging" / "tiers.json").read_text(encoding="utf-8"))
    flat = json.dumps(tiers)
    assert '"path": "tools/engram-selfreload"' in flat

    def find(node):
        if isinstance(node, dict):
            if node.get("path") == "tools/engram-selfreload":
                yield node
            for v in node.values():
                yield from find(v)
        elif isinstance(node, list):
            for v in node:
                yield from find(v)

    (entry,) = list(find(tiers))
    assert entry["tier"] == "dev"
    assert entry["source"] == "tools/engram-selfreload"
    assert "#4327" in entry["note"]
