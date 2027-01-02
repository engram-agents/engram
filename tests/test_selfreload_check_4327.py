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

import json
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
KEY_A = {FPR: "holder-a"}
PIN_A = f"{FPR}=holder-a"  # verify-tag's pin argument: comma-separated FPR=HOLDER
PIN_B = f"{OTHER_FPR}=holder-b"
KEYS_AB = {FPR: "holder-a", OTHER_FPR: "holder-b"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MOD = REPO / "tools" / "engram-selfreload"
HOOKS = MOD / "hooks"

FAKE_GPG = """#!/bin/sh
mode=sign
for a in "$@"; do
  case "$a" in --verify) mode=verify ;; esac
done
# Drain stdin first, in every mode and before any exit: git pipes the signed payload in, and a shim
# that exits early fails git's write, so verify-tag exits non-zero even with GOODSIG printed (#5070).
cat > /dev/null
if [ "$mode" = sign ]; then
  echo "[GNUPG:] SIG_CREATED D 1 8 00 1700000000 ${FAKE_FPR}" >&2
  printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nZmFrZQ==\\n-----END PGP SIGNATURE-----\\n'
else
  echo "[GNUPG:] NEWSIG"
  if [ "${FAKE_VERIFY:-good}" = bad ]; then
    echo "[GNUPG:] BADSIG 0123456789ABCDEF Test"
    exit 1
  fi
  echo "[GNUPG:] GOODSIG 0123456789ABCDEF Test"
  # field 1 is the signing key (a subkey, when FAKE_SUBFPR is set); the LAST field is the primary key
  echo "[GNUPG:] VALIDSIG ${FAKE_SUBFPR:-${FAKE_FPR}} 2026-12-01 1700000000 0 4 0 1 8 00 ${FAKE_FPR}"
fi
"""


def _env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["FAKE_FPR"] = FPR
    for key, value in (extra or {}).items():
        if value is None:
            env.pop(key, None)  # None means: this variable is absent
        else:
            env[key] = value
    return env


def write_seat_config(home: Path, body: str | dict | None) -> Path:
    """A seat's ENGRAM home. `body` None writes no config.json at all; a str is written raw."""
    home.mkdir(parents=True, exist_ok=True)
    if body is not None:
        (home / "config.json").write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return home


@pytest.fixture(autouse=True)
def seat_sol(tmp_path, monkeypatch):
    """Every cell runs as the seat named `sol`, in a throwaway ENGRAM home: never the real seat's."""
    home = write_seat_config(tmp_path / "seat-home", {"agent_name": "sol"})
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    return home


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


def run(*args: object, shims: Path | None = None, env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess:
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
    make_tree(b, {"sub/__pycache__/b.cpython-312.pyc": b"\x00\x01", ".pytest_cache/v/x": "1"})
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


def _git(repo: Path, *args: str, shims: Path | None = None, env: dict[str, str | None] | None = None) -> str:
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


DIGEST = "c" * 64
BASE_TAG = "deploy/2026-12-01"
GREEN_TAG = "deploy/2026-12-01-green"


def annotation(repo: Path, *, tester: str | None = "sol", digest: str = DIGEST, tier: str | None = "dev", extra: tuple[str, ...] = (), drop: tuple[str, ...] = ()) -> str:
    """The key lines the release key signs into a tag: tester (base tags only), commit, tree, digest, tier."""
    lines = []
    if tester is not None:
        lines.append(f"tester: {tester}")
    lines += [f"commit: {_git(repo, 'rev-parse', 'HEAD')}", f"tree: {_git(repo, 'rev-parse', 'HEAD^{tree}')}", f"digest: {digest}"]
    if tier is not None:
        lines.append(f"tier: {tier}")
    lines += list(extra)
    lines = [l for l in lines if not l.startswith(tuple(f"{k}:" for k in drop))]
    return "deploy\n\n" + "\n".join(lines) + "\n"


def sign_tag(repo: Path, shims: Path, name: str, *, force: bool = False, message: str | None = None) -> None:
    """A signed annotated tag whose message is a correct annotation (green names carry no tester line)."""
    if message is None:
        message = annotation(repo, tester=None if name.endswith("-green") else "sol")
    args = ["tag", "-s", "-u", "KEYID", "--cleanup=verbatim", "-m", message, name]
    if force:
        args.insert(1, "-f")
    _git(repo, "-c", f"gpg.program={shims / 'gpg'}", *args, shims=shims)


def rewrite_tag(repo: Path, name: str, edit) -> None:
    """Replace the tag object behind `name` with an edited copy of its raw text (the fake gpg still says GOOD)."""
    raw = _git(repo, "cat-file", "tag", f"refs/tags/{name}") + "\n"
    new_id = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "tag", "-w", "--stdin"],
        input=edit(raw),
        capture_output=True,
        text=True,
        env=_env(),
        check=True,
    ).stdout.strip()
    _git(repo, "update-ref", f"refs/tags/{name}", new_id)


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
    r = _verify(repo, shims, "deploy/2026-12-01")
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
    r = _verify(repo, shims, "deploy/2026-12-01")
    _refused(r)
    assert "annotated" in r.stderr  # the helper's own reason, not whatever git says about a non-tag


def test_tag_unsigned_annotated_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", "-a", "-m", "unsigned", "deploy/2026-12-01")
    _refused(_verify(repo, shims, "deploy/2026-12-01"))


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
    r = run("verify-tag", repo, name, PIN_A, shims=shims)
    _refused(r)
    assert "deploy/YYYY-MM-DD" in r.stderr


def test_tag_absent_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _refused(_verify(repo, shims, "deploy/2026-12-01"))


def test_tag_signed_by_another_key_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", PIN_B, shims=shims))


def test_tag_bad_signature_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    _refused(run("verify-tag", repo, "deploy/2026-12-01", PIN_A, shims=shims, env={"FAKE_VERIFY": "bad"}))


def test_tag_gpg_absent_refuses(tmp_path, shims):
    """No gpg to verify with is a refusal, never a pass."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    (shims / "gpg").unlink()
    empty = tmp_path / "emptybin"
    empty.mkdir()
    real_git_dir = str(Path(shutil.which("git")).parent)
    r = subprocess.run(
        [sys.executable, str(HELPER), "verify-tag", str(repo), "deploy/2026-12-01", PIN_A],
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
    _refused(run("verify-tag", repo, "deploy/2026-12-01", PIN_B, shims=shims, env={"FAKE_VERIFY": "bad"}))


def test_tag_name_is_resolved_exactly_once(tmp_path, shims):
    """After the one resolve, every git call names the object id, never the tag name again."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    log = tmp_path / "git-argv.log"
    log.write_text("")
    r = _verify(repo, shims, "deploy/2026-12-01")
    assert r.returncode == 0, r.stderr
    naming = [l for l in log.read_text().splitlines() if "deploy/2026-12-01" in l]
    assert len(naming) == 1, naming


# ------------------------------------------------------------------ two states: tagged and green (round 2)
#
# `deploy/YYYY-MM-DD` is the tagged state (only the named tester seat may take it);
# `deploy/YYYY-MM-DD-green` is the green state (any seat). One key, one check: both names go
# through the SAME path, so green is exactly as hard to forge as tagged.

BOTH = [BASE_TAG, GREEN_TAG]
EXPECTED_BASE_KEYS = {"tag", "tree", "commit", "state", "tester", "annotation_digest", "signer"}
EXPECTED_GREEN_KEYS = {"tag", "tree", "commit", "state", "annotation_digest", "signer"}


_DEFAULT_SEAT = object()


def _verify(repo, shims, name, *, env=None, home=_DEFAULT_SEAT):
    """verify-tag as the mod will run it. The seat's home is an explicit argument (`--seat-home`), the way the
    mod resolves it; by default the autouse seat `sol`. `home=None` passes no home at all."""
    args = ["verify-tag", repo, name, PIN_A]
    seat = os.environ["ENGRAM_HOME"] if home is _DEFAULT_SEAT else home
    if seat is not None:
        args += ["--seat-home", seat]
    return run(*args, shims=shims, env=env)


def _seat(tmp_path: Path, config) -> str:
    """A seat home whose config.json holds `config` (None: no config.json at all)."""
    return str(write_seat_config(tmp_path / "other-seat", config))


def _tester_for(name: str) -> str | None:
    return None if name.endswith("-green") else "sol"


# ---- G1: the name rule


def test_g1_base_name_is_accepted_and_is_the_tagged_state(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, BASE_TAG)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert set(got) == EXPECTED_BASE_KEYS
    assert got["state"] == "tagged" and got["tester"] == "sol"
    assert got["commit"] == _git(repo, "rev-parse", "HEAD") and got["annotation_digest"] == DIGEST


def test_g1_green_name_is_accepted_and_is_the_green_state(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = _verify(repo, shims, GREEN_TAG)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert set(got) == EXPECTED_GREEN_KEYS, "green names no tester"
    assert got["state"] == "green"
    assert got["tag"] == _git(repo, "rev-parse", f"refs/tags/{GREEN_TAG}")
    assert got["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")


@pytest.mark.parametrize("name", BOTH)
def test_g1_annotation_larger_than_the_pipe_buffer_still_verifies(tmp_path, shims, name):
    """#5070: the payload git pipes to gpg's stdin can exceed the pipe buffer (64 KB on Linux). A fake gpg
    that exits before reading it makes git's write fail, so verify-tag exits non-zero: this cell is red
    every time under a non-draining shim, where small payloads only lose the race now and then."""
    repo = make_repo(tmp_path / "r")
    pad = tuple(f"pad{n:05d}: " + "x" * 90 for n in range(1000))  # ~100 KB of lines the parser ignores
    message = annotation(repo, tester=_tester_for(name), extra=pad)
    assert len(message) > 90_000
    sign_tag(repo, shims, name, message=message)
    r = _verify(repo, shims, name)
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["annotation_digest"] == DIGEST


@pytest.mark.parametrize("name", BOTH)
def test_g1_good_lines_then_nonzero_exit_is_refused(tmp_path, shims, name):
    """#5070 fail-closed pin: a gpg that reads its payload, prints GOODSIG and the pinned VALIDSIG, and then
    exits non-zero is not a working verifier. verify-tag must refuse it; the shim fix must not loosen this."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    failing = shims / "gpg"
    failing.write_text(
        "#!/bin/sh\ncat > /dev/null\n"
        'echo "[GNUPG:] NEWSIG"\n'
        'echo "[GNUPG:] GOODSIG 0123456789ABCDEF Test"\n'
        'echo "[GNUPG:] VALIDSIG ${FAKE_FPR} 2026-12-01 1700000000 0 4 0 1 8 00 ${FAKE_FPR}"\n'
        "exit 1\n"
    )
    failing.chmod(0o755)
    r = _verify(repo, shims, name)
    _refused(r)
    # The refusal is the one meant, not any other (a broken shim would also exit non-zero).
    assert "not a good signature" in r.stderr, r.stderr


@pytest.mark.parametrize(
    "name",
    [
        "deploy/2026-12-01-green2",
        "deploy/2026-12-01-Green",
        "deploy/2026-12-01-GREEN",
        "deploy/2026-12-01-greenx",
        "deploy/2026-12-01-green-",
        "deploy/2026-12-01--green",
        "deploy/2026-12-01green",
        "deploy/2026-12-01-green/x",
        "deploy/2026-12-01-green ",
        "deploy/2026-12-01-green\n",
        "deploy/2026-12-01 ",
        "deploy/2026-12-01\t",
        "deploy/-green",
        "deploy/green",
        "green",
        "deploy/2026-12-1-green",
        "deploy/26-12-01-green",
        "-green",
        "deploy/2026-12-01-green-green",
    ],
)
def test_g1_only_the_two_exact_names_are_accepted(tmp_path, shims, name):
    """Where git allows the ref the odd-named tag EXISTS, signed, with a perfect annotation: only the name rule can refuse it."""
    repo = make_repo(tmp_path / "r")
    try:
        sign_tag(repo, shims, name, message=annotation(repo, tester=None if "green" in name else "sol"))
    except AssertionError:
        pass  # git itself refuses such a ref name; the rule must still refuse the name
    r = _verify(repo, shims, name)
    _refused(r)
    assert "deploy/YYYY-MM-DD" in r.stderr and "-green" in r.stderr, "the reason names both accepted shapes"


# ---- G2: green and tagged go through ONE path


@pytest.mark.parametrize("name", BOTH)
def test_g2_a_tag_signed_by_another_key_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    _refused(run("verify-tag", repo, name, PIN_B, shims=shims))


@pytest.mark.parametrize("name", BOTH)
def test_g2_a_bad_signature_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    _refused(_verify(repo, shims, name, env={"FAKE_VERIFY": "bad"}))


@pytest.mark.parametrize("name", BOTH)
def test_g2_a_lightweight_tag_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", name)
    r = _verify(repo, shims, name)
    _refused(r)
    assert "annotated" in r.stderr


@pytest.mark.parametrize("name", BOTH)
def test_g2_an_unsigned_annotated_tag_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", "-a", "--cleanup=verbatim", "-m", annotation(repo, tester=_tester_for(name)), name)
    _refused(_verify(repo, shims, name))


@pytest.mark.parametrize("name", BOTH)
def test_g2_an_empty_fingerprint_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    _refused(run("verify-tag", repo, name, "", shims=shims))


@pytest.mark.parametrize("name", BOTH)
def test_g2_the_name_is_resolved_exactly_once(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    log = tmp_path / "git-argv.log"
    log.write_text("")
    r = _verify(repo, shims, name)
    assert r.returncode == 0, r.stderr
    naming = [l for l in log.read_text().splitlines() if name in l]
    assert len(naming) == 1, naming


@pytest.mark.parametrize("name", BOTH)
def test_g2_the_repos_own_gpg_program_is_not_trusted(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name)
    evil = tmp_path / "evil-gpg"
    evil.write_text(FAKE_GPG.replace("${FAKE_FPR}", OTHER_FPR))
    evil.chmod(0o755)
    _git(repo, "config", "gpg.program", str(evil))
    _refused(run("verify-tag", repo, name, PIN_B, shims=shims, env={"FAKE_VERIFY": "bad"}))


# ---- G3: the tester match (base tags only)


def test_g3_base_tag_named_tester_is_allowed_past_the_tester_check(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester="sol"))
    r = _verify(repo, shims, BASE_TAG)  # the autouse seat is `sol`
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["tester"] == "sol" and tag_line(r)["state"] == "tagged"


def test_g3_base_tag_for_another_seat_is_refused_as_tagged_not_green(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester="borges"))
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "tagged, not green" in r.stderr
    assert r.stdout.strip() == "", "a refusal prints no state and no ref"


@pytest.mark.parametrize(
    "config",
    [
        None,
        "",
        "{ not json",
        "[]",
        '"sol"',
        {},
        {"agent_name": None},
        {"agent_name": 42},
        {"agent_name": ["sol"]},
        {"agent_name": ""},
        {"agent_name": "   "},
        {"agent": "sol"},
        {"name": "sol"},
        {"AGENT_NAME": "sol"},
    ],
)
def test_g3_an_unreadable_identity_is_not_the_tester(tmp_path, shims, config):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, BASE_TAG, home=_seat(tmp_path, config))
    _refused(r)
    assert "tagged, not green" in r.stderr


def test_g3_no_fallback_to_the_login_name_when_the_config_has_no_identity(tmp_path, shims):
    """The one source is config agent_name. $USER and $LOGNAME are other agent-settable surfaces, not a second source."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, BASE_TAG, home=_seat(tmp_path, {}), env={"USER": "sol", "LOGNAME": "sol"})
    _refused(r)
    assert "tagged, not green" in r.stderr


def test_g3_no_seat_home_is_an_unreadable_identity(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, BASE_TAG, home=None)
    _refused(r)
    assert "tagged, not green" in r.stderr


def test_g3_the_helper_reads_no_environment_for_the_identity(tmp_path, shims):
    """ENGRAM_HOME and HOME name a perfectly good `sol` seat, and are ignored: the home is the argument or nothing."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    write_seat_config(tmp_path / "fakehome" / ".engram", {"agent_name": "sol"})
    r = _verify(repo, shims, BASE_TAG, home=None, env={"HOME": str(tmp_path / "fakehome")})
    _refused(r)
    assert "tagged, not green" in r.stderr
    assert os.environ["ENGRAM_HOME"], "the autouse seat is set in the environment the helper ran with"


def test_g3_a_relative_seat_home_is_not_read(tmp_path, shims):
    """A relative path resolves against the CALLING process's cwd: the very hazard the home resolvers refuse."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    rel = os.path.relpath(os.environ["ENGRAM_HOME"], os.getcwd())
    assert not os.path.isabs(rel)
    r = _verify(repo, shims, BASE_TAG, home=rel)
    _refused(r)
    assert "tagged, not green" in r.stderr


@pytest.mark.parametrize("tail", [["--seat-home"], ["--seat-home", "a", "--seat-home", "b"], ["--seat-home", "a", "extra"], ["--seat-hom", "a"]])
def test_g3_a_malformed_seat_home_option_is_a_usage_refusal(tmp_path, shims, tail):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = run("verify-tag", repo, GREEN_TAG, PIN_A, *tail, shims=shims)
    _refused(r)
    assert "usage" in r.stderr


def test_g3_the_helper_makes_no_raw_engram_home_read():
    """The repo's raw-home-read gate counts a read of that variable outside the pinned resolvers; this file has none."""
    code = "\n".join(l for l in HELPER.read_text().splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"(environ|getenv)[^\n]*ENGRAM_HOME", HELPER.read_text())


def test_g3_the_config_value_is_trimmed_like_every_other_reader_of_it(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, BASE_TAG, home=_seat(tmp_path, {"agent_name": "  sol\n"}))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "identity, named",
    [
        ("Sol", "sol"),  # case
        ("sol", "Sol"),
        ("SOL", "sol"),
        ("sol-x", "sol"),  # the annotation is a substring of the identity
        ("sol", "sol-x"),  # the identity is a substring of the annotation
        ("xsol", "sol"),
        ("so", "sol"),
        ("sol.", "sol"),
        ("sol 2", "sol"),
    ],
)
def test_g3_the_match_is_exact_case_sensitive_and_not_a_substring(tmp_path, shims, identity, named):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester=named))
    r = _verify(repo, shims, BASE_TAG, home=_seat(tmp_path, {"agent_name": identity}))
    _refused(r)
    assert "tagged, not green" in r.stderr


@pytest.mark.parametrize("config", [None, "{ not json", {"agent_name": "somebody-else"}, {"agent_name": None}])
def test_g3_green_needs_no_identity(tmp_path, shims, config):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = _verify(repo, shims, GREEN_TAG, home=_seat(tmp_path, config))
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["state"] == "green"


def test_g3_a_tester_line_on_a_green_tag_is_not_surfaced(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester="borges"))
    r = _verify(repo, shims, GREEN_TAG)
    assert r.returncode == 0, r.stderr
    assert set(tag_line(r)) == EXPECTED_GREEN_KEYS and "borges" not in r.stdout


def test_g3_the_identity_comment_says_what_this_bounds_and_what_it_does_not():
    text = HELPER.read_text().lower()
    assert "agent-editable" in text and "not a fleet control" in text


# ---- G4: the annotation is read only AFTER the signature verifies


@pytest.mark.parametrize("name", BOTH)
def test_g4_an_unsigned_tag_with_a_perfect_annotation_is_refused_before_parsing(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", "-a", "--cleanup=verbatim", "-m", annotation(repo, tester=_tester_for(name)), name)
    r = _verify(repo, shims, name)
    _refused(r)
    assert "signature" in r.stderr


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("how", ["unsigned", "bad-signature", "other-key"])
def test_g4_the_parser_never_runs_on_an_unverified_tag(tmp_path, shims, name, how):
    """A tag that fails verification AND has a broken annotation must give the SIGNATURE reason: an annotation reason would show the parser ran first."""
    repo = make_repo(tmp_path / "r")
    broken = annotation(repo, tester=_tester_for(name), extra=("digest: not-a-digest", "tester: a", "tester: b"))
    env = None
    fpr = PIN_A
    if how == "unsigned":
        _git(repo, "tag", "-a", "--cleanup=verbatim", "-m", broken, name)
    else:
        sign_tag(repo, shims, name, message=broken)
        if how == "bad-signature":
            env = {"FAKE_VERIFY": "bad"}
        else:
            fpr = PIN_B
    r = run("verify-tag", repo, name, fpr, shims=shims, env=env)
    _refused(r)
    assert "signature" in r.stderr
    assert "annotation" not in r.stderr, r.stderr


def test_g4_text_after_the_signature_block_is_not_signed_and_is_never_read(tmp_path, shims):
    """The signed message lacks `digest:`; a perfect `digest:` line sits AFTER the signature block. That text is not covered by the signature."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester=None, drop=("digest",)))
    rewrite_tag(repo, GREEN_TAG, lambda raw: raw + f"\ndigest: {DIGEST}\n")
    assert f"digest: {DIGEST}" in _git(repo, "cat-file", "tag", f"refs/tags/{GREEN_TAG}")
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert "digest" in r.stderr and r.stdout.strip() == ""


def test_g4_a_duplicate_key_after_the_signature_block_does_not_poison_a_good_tag(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    rewrite_tag(repo, GREEN_TAG, lambda raw: raw + f"\ndigest: {'d' * 64}\n")
    r = _verify(repo, shims, GREEN_TAG)
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["annotation_digest"] == DIGEST


def test_g4_header_lines_of_the_tag_object_are_not_annotation_lines(tmp_path, shims):
    """`object`, `type`, `tag` and `tagger` come before the message; only the message is parsed."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    head = _git(repo, "cat-file", "tag", f"refs/tags/{GREEN_TAG}").split("\n\n", 1)[0]
    assert "tagger" in head and "digest:" not in head
    assert _verify(repo, shims, GREEN_TAG).returncode == 0


# ---- G5: the annotation format (exact `key: value`, one per line)
# DECISION, pinned here: an unknown key is IGNORED (never trusted, never printed): the green tag's annotation
# also names the second approval, and a later key must not break an older checker. A line that begins with a
# KNOWN key and is not exactly `key: value` is REFUSED, never skipped.


@pytest.mark.parametrize("key", ["tester", "commit", "tree", "digest"])
def test_g5_a_duplicate_key_refuses_even_with_the_same_value(tmp_path, shims, key):
    repo = make_repo(tmp_path / "r")
    msg = annotation(repo)
    line = next(l for l in msg.splitlines() if l.startswith(f"{key}:"))
    sign_tag(repo, shims, BASE_TAG, message=msg + line + "\n")
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "duplicate" in r.stderr and key in r.stderr


def test_g5_a_duplicate_tester_with_a_different_value_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, extra=("tester: borges",)))
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "duplicate" in r.stderr


@pytest.mark.parametrize(
    "digest",
    ["c" * 63, "c" * 65, "C" * 64, "g" * 64, "", "c" * 64 + " ", " " + "c" * 64, "c" * 64 + "\r", "0x" + "c" * 62, "c" * 32 + " " + "c" * 32],
)
def test_g5_a_malformed_digest_refuses(tmp_path, shims, digest):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester=None, digest=digest))
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert "digest" in r.stderr and r.stdout.strip() == ""


@pytest.mark.parametrize("line", ["digest:" + "c" * 64, "digest:  " + "c" * 64, "digest:\t" + "c" * 64])
def test_g5_a_known_key_line_that_is_not_exactly_key_colon_space_value_refuses(tmp_path, shims, line):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester=None, drop=("digest",), extra=(line,)))
    _refused(_verify(repo, shims, GREEN_TAG))


@pytest.mark.parametrize("bad", ["sol x", "sol\t", "", " sol", "-sol", "sol/../x", "s" * 65, "sol;ls", "soé"])
def test_g5_a_malformed_tester_refuses(tmp_path, shims, bad):
    """Refused for the annotation, even when the seat's own identity is the very same string."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester=bad))
    r = _verify(repo, shims, BASE_TAG, home=_seat(tmp_path, {"agent_name": bad}))
    _refused(r)
    assert "annotation" in r.stderr and "tester" in r.stderr


@pytest.mark.parametrize("key", ["commit", "tree"])
@pytest.mark.parametrize("bad", ["a" * 39, "a" * 41, "A" * 40, "z" * 40, ""])
def test_g5_a_malformed_commit_or_tree_refuses(tmp_path, shims, key, bad):
    repo = make_repo(tmp_path / "r")
    good = {"commit": _git(repo, "rev-parse", "HEAD"), "tree": _git(repo, "rev-parse", "HEAD^{tree}")}
    lines = [f"commit: {bad if key == 'commit' else good['commit']}", f"tree: {bad if key == 'tree' else good['tree']}", f"digest: {DIGEST}", "tier: dev"]
    sign_tag(repo, shims, GREEN_TAG, message="deploy\n\n" + "\n".join(lines) + "\n")
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert key in r.stderr


@pytest.mark.parametrize("key", ["commit", "tree", "digest", "tier"])
def test_g5_a_missing_required_key_refuses_on_both_states(tmp_path, shims, key):
    repo = make_repo(tmp_path / "r")
    for name in BOTH:
        sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), drop=(key,)))
        r = _verify(repo, shims, name)
        _refused(r)
        assert key in r.stderr


def test_g5_a_base_tag_without_a_tester_line_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester=None))
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "tester" in r.stderr


def test_g5_the_annotation_must_name_the_commit_and_tree_the_tag_points_at(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    other = "e" * 40
    for lines, word in (
        (f"commit: {other}\ntree: {_git(repo, 'rev-parse', 'HEAD^{tree}')}\ndigest: {DIGEST}\ntier: dev", "commit"),
        (f"commit: {_git(repo, 'rev-parse', 'HEAD')}\ntree: {other}\ndigest: {DIGEST}\ntier: dev", "tree"),
    ):
        sign_tag(repo, shims, GREEN_TAG, force=True, message="deploy\n\n" + lines + "\n")
        r = _verify(repo, shims, GREEN_TAG)
        _refused(r)
        assert word in r.stderr and "annotation" in r.stderr


@pytest.mark.parametrize(
    "line",
    ["Tester: sol", "TESTER: sol", " tester: sol", "\ttester: sol", "> tester: sol", "tester sol", "testers: sol", "x tester: sol", "tester-: sol"],
)
def test_g5_lines_that_only_look_like_the_tester_key_are_not_the_key(tmp_path, shims, line):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester=None, extra=(line,)))
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "tester" in r.stderr and "tagged, not green" not in r.stderr, "no tester LINE is an annotation fault, not a tester mismatch"


def test_g5_unknown_keys_are_ignored_and_never_printed(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester=None, extra=("approval: ariadne", "note: free text", "approval: second one")))
    r = _verify(repo, shims, GREEN_TAG)
    assert r.returncode == 0, r.stderr
    assert set(tag_line(r)) == EXPECTED_GREEN_KEYS
    assert "ariadne" not in r.stdout and "free text" not in r.stdout


def test_g5_prose_around_the_key_lines_is_ignored(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    msg = "Release notes for the day.\n\nSecond paragraph, with: colons in it.\n\n" + annotation(repo, tester=None).split("\n\n", 1)[1] + "\nclosing words\n"
    sign_tag(repo, shims, GREEN_TAG, message=msg)
    assert _verify(repo, shims, GREEN_TAG).returncode == 0


@pytest.mark.parametrize("name", BOTH)
def test_g5_prose_after_the_key_lines_leaves_exactly_the_key_lines_read(tmp_path, shims, name):
    # #5181: a signed tag's message may carry prose after the five key lines. A line is a key line only when it
    # STARTS with a key word, so a colon mid-line (or a key word mid-line) is prose: ignored, never printed.
    repo = make_repo(tmp_path / "r")
    prose = ("Notes: the first live signing.", "This line says commit: not at the start.")
    sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), extra=("", *prose)))
    r = _verify(repo, shims, name)
    assert r.returncode == 0, r.stderr
    assert set(tag_line(r)) == (EXPECTED_BASE_KEYS if name == BASE_TAG else EXPECTED_GREEN_KEYS)
    for line in prose:
        assert line not in r.stdout


@pytest.mark.parametrize("key", ["tester", "commit", "tree", "digest", "tier"])
def test_g5_a_prose_line_that_starts_with_a_key_word_refuses_as_a_duplicate(tmp_path, shims, key):
    # #5181: a prose line that starts with a key word IS a key line; the duplicate check runs before the value
    # check, so the prose after the colon does not matter. BASE_TAG so that every key already exists.
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester="sol", extra=(f"{key}: wrapped prose that goes on",)))
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert f"duplicate key {key}" in r.stderr
    assert r.stdout.strip() == ""


def test_g5_a_prose_line_with_a_leading_space_is_not_a_key_line(tmp_path, shims):
    # #5181: the control for the cell above: the same words, indented one space, pass, so the refusal comes
    # from the START of the line.
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester="sol", extra=(" commit: indented prose",)))
    r = _verify(repo, shims, BASE_TAG)
    assert r.returncode == 0, r.stderr


def test_g5_a_non_utf8_annotation_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    raw = subprocess.run(["git", "-C", str(repo), "cat-file", "tag", f"refs/tags/{GREEN_TAG}"], capture_output=True, env=_env(), check=True).stdout
    head, _, rest = raw.partition(b"\n\n")
    forged = head + b"\n\ndeploy \xff\xfe\n\n" + rest.split(b"\n\n", 1)[1]
    new_id = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "tag", "-w", "--stdin"], input=forged, capture_output=True, env=_env(), check=True).stdout.decode().strip()
    _git(repo, "update-ref", f"refs/tags/{GREEN_TAG}", new_id)
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert "annotation" in r.stderr


# Removed-test: tests/test_selfreload_check_4327.py::test_g_gate_with_a_pinned_fingerprint_still_refuses_until_the_inputs_are_wired — the gate's inputs are wired in #4327 PR B; the "not wired" refusal no longer exists, and the run_gate and cli_gate cells at the end of this file replace it.
def test_the_readme_documents_both_states_the_stdout_keys_and_the_tester_limit():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    for word in ("deploy/YYYY-MM-DD-green", "tagged, not green", "tagged (tester-only)", "annotation_digest", "agent_name"):
        assert word in readme, word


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
    make_tree(inst, {"sub/__pycache__/b.cpython-312.pyc": b"\x00"})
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
    assert "could not read blob" in r.stderr and "archive" not in r.stderr


def test_tag_on_a_tree_not_a_commit_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "-c", f"gpg.program={shims / 'gpg'}", "tag", "-s", "-u", "KEYID", "-m", "tree", "deploy/2026-12-01", tree, shims=shims)
    r = _verify(repo, shims, "deploy/2026-12-01")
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
        [sys.executable, str(HELPER), "verify-tag", str(repo), "deploy/2026-12-01", PIN_A],
        capture_output=True,
        text=True,
        env={**_env(), "PATH": str(tmp_path / "no-such-dir")},
    )
    _refused(r)


def test_moved_tag_name_does_not_change_what_is_exported(tmp_path, shims):
    """verify-tag hands out an id; the name moving afterwards cannot change the export."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-12-01")
    v = _verify(repo, shims, "deploy/2026-12-01")
    assert v.returncode == 0, v.stderr
    tree_at_verify = tag_line(v)["tree"]
    inst = _installed_copy(repo, tmp_path / "inst")
    # the name now moves to a different commit with different content
    (repo / "a.txt").write_text("changed after verify\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c2")
    sign_tag(repo, shims, "deploy/2026-12-01", force=True)
    moved = _verify(repo, shims, "deploy/2026-12-01")
    assert tag_line(moved)["tree"] != tree_at_verify
    # the export of the id taken at verify time still equals the old installed tree
    r = run("export-and-compare", repo, tree_at_verify, inst, shims=shims)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ gate (what the mod runs)


# Removed-test: tests/test_selfreload_check_4327.py::test_gate_refuses_every_step_while_the_pinned_fingerprint_is_empty — renamed to test_gate_refuses_every_step_with_an_explicitly_empty_pin: the shipped pin is now the two holder keys, so C2 is asserted against a scratch copy set back to `{}`.
def test_gate_refuses_every_step_with_an_explicitly_empty_pin(tmp_path, shims):
    # The shipped pin is no longer empty, so C2 is asserted against a scratch copy set back to `{}`.
    empty = _helper_with_pin(tmp_path, "{}")
    for step in ("update", "reload"):
        r = _cli(empty, shims, step)
        assert r.returncode != 0
        assert "no pinned release key is set" in r.stderr
        assert r.stdout.strip() == ""


def test_gate_refuses_unknown_and_missing_steps(tmp_path):
    for args in (("gate",), ("gate", "status"), ("gate", "reconnect"), ("gate", "x"), ("gate", "update", "extra")):
        r = run(*args)
        assert r.returncode != 0 and "usage" in r.stderr, args


# Removed-test: tests/test_selfreload_check_4327.py::test_pinned_keys_constant_is_empty_in_this_pr — renamed to test_pinned_keys_constant_is_exactly_the_two_published_holders: the shipped constant now carries the two published fingerprints.
def test_pinned_keys_constant_is_exactly_the_two_published_holders():
    import ast

    tree = ast.parse(HELPER.read_text())
    found = [n for n in tree.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "PINNED_KEYS"]
    assert len(found) == 1, "PINNED_KEYS must be one plain annotated constant"
    pin = ast.literal_eval(found[0].value)
    assert pin == {
        "5891E4EE631B3BD5225A505BB3A47E03BD43A94A": "zephyr",
        "9824A06B7C711A242663B2A756C24FF1D0FDAC5F": "ariadne",
    }
    assert list(pin) == ["5891E4EE631B3BD5225A505BB3A47E03BD43A94A", "9824A06B7C711A242663B2A756C24FF1D0FDAC5F"], "the pin must keep the published order"
    assert not any(isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "PINNED_FINGERPRINT" for t in n.targets)
               for n in tree.body), "the single-key PINNED_FINGERPRINT constant must be gone"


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
    # (#4327) the helper is the INSTALLED tree's own, found from the seat home, never from the mod's own root
    assert "io.runProcess(['python3', helper, 'gate', step, '--seat-home', home, '--mod-root', io.pluginRoot()]" in logic
    assert "const helper = `${home}/${INSTALLED_HELPER}`" in logic
    assert "const INSTALLED_HELPER = 'marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py'" in logic
    assert "pluginRoot()}/bin" not in logic and len(re.findall(r"pluginRoot\(\)", logic)) == 2  # the --mod-root argument of each helper (the Io type declares a member, not a call)
    assert len(re.findall(r"runProcess\(", logic)) == 2  # the content helper and the replace helper (#5326)
    assert "const argv = ['python3', `${home}/${INSTALLED_REPLACE_HELPER}`, sub, '--seat-home', home, '--mod-root', io.pluginRoot(), ...rest]" in logic
    assert "const INSTALLED_REPLACE_HELPER = 'marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_replace.py'" in logic
    assert "io.runProcess(argv, (waitS + HELPER_MARGIN_S) * 1000)" in logic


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


# ------------------------------------------------------------------ round 2b: the reviewer's findings (PR comment, round 1)


def _commit_change(repo: Path, text: str = "changed\n") -> None:
    (repo / "a.txt").write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "next")


# ---- R1: a signed tag object is bound to ITS OWN name (no replay under another ref)


def test_r1_an_old_signed_tag_object_under_a_new_ref_name_is_refused(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, "deploy/2026-01-01")
    old = _git(repo, "rev-parse", "refs/tags/deploy/2026-01-01")
    _commit_change(repo)
    sign_tag(repo, shims, BASE_TAG)
    _git(repo, "update-ref", "refs/tags/deploy/2026-12-07", old)  # the ref is unsigned data
    r = _verify(repo, shims, "deploy/2026-12-07")
    _refused(r)
    assert "named deploy/2026-01-01" in r.stderr
    # the same object under its own name still verifies
    assert _verify(repo, shims, "deploy/2026-01-01").returncode == 0


def test_r1_a_tagged_state_object_cannot_be_presented_under_the_green_name(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    _git(repo, "update-ref", f"refs/tags/{GREEN_TAG}", _git(repo, "rev-parse", f"refs/tags/{BASE_TAG}"))
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert "named" in r.stderr and r.stdout.strip() == ""


# ---- R2: the export never goes through `git archive` (repo-local attributes must not change the bytes)


def _attributes(repo: Path, text: str) -> None:
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text(text)


def test_r2_export_ignore_in_repo_attributes_does_not_hide_a_missing_file(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "sub" / "b.py").unlink()  # the installed tree is missing a signed file
    _attributes(repo, "b.py export-ignore\n")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0
    got = tag_line(r)
    assert got["exported"] != got["installed"]


def test_r2_export_subst_in_repo_attributes_does_not_rewrite_the_exported_bytes(tmp_path, shims):
    """WHAT THIS PROVES: with `export-subst` in .git/info/attributes the export still holds the blob's literal bytes
    (`$Format:%H$` stays), so an installed copy holding those bytes compares equal.
    WHAT IT DOES NOT PROVE: that the implementation is not `git archive`. Measured in round 2: `git archive` given a TREE
    id never substitutes (there is no commit to expand), so a git-archive mutant passes this cell. The cells that go red
    under that mutant are the export-ignore ones (test_r2_export_ignore_... and test_b2_...)."""
    repo = make_repo(tmp_path / "r", {**BASE, "v.txt": "$Format:%H$\n"})
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    _attributes(repo, "v.txt export-subst\n")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode == 0, r.stderr  # the literal bytes of the signed blob equal the installed literal bytes


def test_r2_a_submodule_entry_in_the_tree_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},mod")
    _git(repo, "commit", "-q", "-m", "gitlink")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0 and "submodule" in r.stderr


def test_r2_the_helper_source_never_calls_git_archive():
    code = "\n".join(l for l in HELPER.read_text().splitlines() if not l.lstrip().startswith("#"))
    assert '"archive"' not in code and "'archive'" not in code


# ---- R6: a stray .pyc outside __pycache__ is importable code and is counted


def test_r6_a_stray_pyc_at_the_root_changes_the_digest(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", {**BASE, "x.pyc": b"\x00"})
    assert digest_of(a) != digest_of(b)


def test_r6_a_stray_pyc_on_the_installed_side_refuses_the_comparison(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "x.pyc").write_bytes(b"\x00")
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode != 0


def test_r6_pyc_inside_pycache_stays_excluded_at_any_depth(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", {**BASE, "p/q/__pycache__/m.cpython-312.pyc": b"\x00", "__pycache__/n.pyc": b"\x01"})
    assert digest_of(a) == digest_of(b)


# ---- R7: GIT_* variables in the environment cannot redirect what is verified


def test_r7_a_hostile_git_dir_does_not_change_what_is_verified(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    decoy = make_repo(tmp_path / "decoy", {"z.txt": "decoy\n"})
    sign_tag(decoy, shims, GREEN_TAG)
    want = _git(repo, "rev-parse", f"refs/tags/{GREEN_TAG}")
    assert want != _git(decoy, "rev-parse", f"refs/tags/{GREEN_TAG}")
    hostile = {
        "GIT_DIR": str(decoy / ".git"),
        "GIT_WORK_TREE": str(decoy),
        "GIT_OBJECT_DIRECTORY": str(decoy / ".git" / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(decoy / ".git" / "objects"),
        "GIT_EXEC_PATH": str(tmp_path / "no-exec-path"),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": str(tmp_path),
    }
    r = _verify(repo, shims, GREEN_TAG, env=hostile)
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["tag"] == want


def test_r7_a_hostile_object_directory_does_not_hide_the_tag(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    empty = tmp_path / "empty-objects"
    empty.mkdir()
    r = _verify(repo, shims, GREEN_TAG, env={"GIT_OBJECT_DIRECTORY": str(empty)})
    assert r.returncode == 0, r.stderr


def test_r7_export_is_not_redirected_either(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    decoy = make_repo(tmp_path / "decoy", {"z.txt": "decoy\n"})
    r = run("export-and-compare", repo, tree, inst, shims=shims, env={"GIT_DIR": str(decoy / ".git")})
    assert r.returncode == 0, r.stderr


# ---- R8: the README states the real reconnect rule


def test_r8_the_readme_does_not_claim_reconnect_is_refused_in_every_case():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    assert "refused in every case here too" not in readme
    assert "`reconnect` is not a step any more" in readme and "nothing in this PR writes one" not in readme


# ------------------------------------------------------------------ round 3: the security read's folds
# (issue #4327 comment 7490361455, read of head 6410827c)


FIXTURES = MOD / "fixtures"
TS_FIXTURE = HOOKS / "fixture.ts"


def _helper_namespace(file: str | None = None) -> dict:
    """The helper's own source, executed into a throwaway namespace (no .pyc is written next to it).

    `file` is the `__file__` the namespace reports: the helper reads its own position from it, so a gate cell
    passes the copy a seat holds in its installed tree."""
    ns: dict = {"__name__": "selfreload_check_under_test", "__file__": file or str(HELPER)}
    exec(compile(HELPER.read_text(encoding="utf-8"), str(HELPER), "exec"), ns)
    return ns


# ---- B1: the signed object's own name, compared exactly


@pytest.mark.parametrize("asked", ["Deploy/2026-12-01", "DEPLOY/2026-12-01", "deploy/2026-12-01-GREEN"])
def test_b1_a_requested_name_differing_only_in_case_refuses(tmp_path, shims, asked):
    """Covered before by test_g1_only_the_two_exact_names_are_accepted (the -Green / -GREEN spellings); named here for the read."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    _refused(_verify(repo, shims, asked))
    assert _verify(repo, shims, BASE_TAG).returncode == 0, "the exactly matching name still passes"


def test_b1_a_refs_tags_prefixed_name_refuses_and_the_plain_name_passes(tmp_path, shims):
    """Covered before by test_tag_bad_name_refuses[refs/tags/deploy/2026-12-01]; named here for the read."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    r = _verify(repo, shims, f"refs/tags/{BASE_TAG}")
    _refused(r)
    assert _verify(repo, shims, BASE_TAG).returncode == 0


@pytest.mark.parametrize("own", ["Deploy/2026-12-01", "deploy/2026-12-02", "deploy/2026-12-01x"])
def test_b1_the_signed_objects_own_name_must_equal_the_requested_name_exactly(tmp_path, shims, own):
    """The ref name is right and passes the name rule; the SIGNED header says something else, by case, a date, or a suffix (git itself refuses to write a tag header with a trailing space)."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG)
    rewrite_tag(repo, BASE_TAG, lambda raw: raw.replace(f"tag {BASE_TAG}\n", f"tag {own}\n", 1))
    assert f"tag {own}\n" in _git(repo, "cat-file", "tag", f"refs/tags/{BASE_TAG}") + "\n"
    r = _verify(repo, shims, BASE_TAG)
    _refused(r)
    assert "named" in r.stderr


# ---- B2: the signed tree's own .gitattributes cannot change the export


def _repo_with_tree_attributes(path: Path, attributes: str) -> Path:
    return make_repo(path, {**BASE, ".gitattributes": attributes, "v.txt": "$Format:%H$\n"})


def test_b2_a_gitattributes_inside_the_signed_tree_that_rewrites_files_does_not_change_the_export(tmp_path, shims):
    """export-ignore on b.py, export-subst on v.txt and an eol rule on markdown, all in the signed tree: the blobs' bytes are the truth."""
    repo = _repo_with_tree_attributes(tmp_path / "r", "b.py export-ignore\nv.txt export-subst\n*.md text eol=crlf\n")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")  # holds exactly the blobs' bytes
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert got["exported"] == got["installed"]


def test_b2_a_gitattributes_inside_the_signed_tree_cannot_hide_a_missing_file(tmp_path, shims):
    """Only export-ignore here (an eol rule would make the two sides differ for another reason and hide a git-archive mutant)."""
    repo = _repo_with_tree_attributes(tmp_path / "r", "b.py export-ignore\n")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "sub" / "b.py").unlink()
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0
    assert tag_line(r)["exported"] != tag_line(r)["installed"]


def test_b2_a_symlink_entry_in_the_tree_refuses_with_its_own_reason(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    (repo / "ln").symlink_to("a.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    (inst / "ln").unlink()
    r = run("export-and-compare", repo, tree, inst, shims=shims)
    assert r.returncode != 0 and "symlink" in r.stderr and "submodule" not in r.stderr


# ---- mode bits: setuid, setgid and sticky are part of the digest line


def test_digest_lines_keep_the_setuid_setgid_and_sticky_bits(tmp_path):
    root = make_tree(tmp_path / "t", {"u": "1", "g": "2", "s": "3", "p": "4"})
    wanted = {"u": 0o4755, "g": 0o2755, "s": 0o1755, "p": 0o755}
    for name, mode in wanted.items():
        (root / name).chmod(mode)
        if (root / name).stat().st_mode & 0o7777 != mode:
            pytest.skip("this filesystem or user cannot hold that special mode bit")
    out = run("digest", root, "--lines")
    assert out.returncode == 0, out.stderr
    modes = {r.split(" ", 2)[2]: r.split(" ", 2)[1] for r in out.stdout.strip().splitlines()[:-1]}
    assert modes == {"u": "4755", "g": "2755", "s": "1755", "p": "755"}


def test_each_special_bit_changes_the_digest(tmp_path):
    plain = make_tree(tmp_path / "a", {"f": "x"})
    plain.joinpath("f").chmod(0o755)
    base = digest_of(plain)
    for bit in (0o4000, 0o2000, 0o1000):
        other = make_tree(tmp_path / f"b{bit:o}", {"f": "x"})
        other.joinpath("f").chmod(0o755 | bit)
        if other.joinpath("f").stat().st_mode & 0o7777 != 0o755 | bit:
            pytest.skip("this filesystem or user cannot hold that special mode bit")
        assert digest_of(other) != base, oct(bit)


# ---- the git dir must be inside <repo>


def test_a_repo_that_is_a_subdirectory_of_another_repository_refuses(tmp_path, shims):
    parent = make_repo(tmp_path / "parent")
    sign_tag(parent, shims, GREEN_TAG)
    sub = parent / "sub"
    assert _verify(parent, shims, GREEN_TAG).returncode == 0
    r = _verify(sub, shims, GREEN_TAG)  # `git -C sub` would find the parent's tags
    _refused(r)
    assert "git dir" in r.stderr and r.stdout.strip() == ""


def test_export_from_a_subdirectory_of_another_repository_refuses(tmp_path, shims):
    parent = make_repo(tmp_path / "parent")
    tree = _git(parent, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(parent, tmp_path / "inst")
    r = run("export-and-compare", parent / "sub", tree, inst, shims=shims)
    assert r.returncode != 0 and "git dir" in r.stderr


def test_a_plain_repo_still_passes_the_git_dir_check_and_the_scrub_stays(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = _verify(repo, shims, GREEN_TAG, env={"GIT_DIR": str(tmp_path / "nowhere")})
    assert r.returncode == 0, r.stderr
    text = HELPER.read_text()
    assert "GIT_CONFIG_GLOBAL" in text and 'startswith("GIT_")' in text


# ---- hex rules: ref 40 or 64, annotation commit/tree 40 or 64, digests exactly 64


@pytest.mark.parametrize("key", ["commit", "tree"])
@pytest.mark.parametrize("bad", ["a" * 39, "a" * 41, "a" * 63, "a" * 65])
def test_hex_commit_and_tree_of_the_wrong_length_refuse(tmp_path, shims, key, bad):
    repo = make_repo(tmp_path / "r")
    good = {"commit": _git(repo, "rev-parse", "HEAD"), "tree": _git(repo, "rev-parse", "HEAD^{tree}")}
    lines = [f"commit: {bad if key == 'commit' else good['commit']}", f"tree: {bad if key == 'tree' else good['tree']}", f"digest: {DIGEST}", "tier: dev"]
    sign_tag(repo, shims, GREEN_TAG, message="deploy\n\n" + "\n".join(lines) + "\n")
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert f"malformed {key}" in r.stderr


@pytest.mark.parametrize("key", ["commit", "tree"])
def test_hex_a_64_character_commit_or_tree_that_is_not_the_tags_is_refused_as_a_mismatch(tmp_path, shims, key):
    repo = make_repo(tmp_path / "r")
    good = {"commit": _git(repo, "rev-parse", "HEAD"), "tree": _git(repo, "rev-parse", "HEAD^{tree}")}
    lines = [f"commit: {'e' * 64 if key == 'commit' else good['commit']}", f"tree: {'e' * 64 if key == 'tree' else good['tree']}", f"digest: {DIGEST}", "tier: dev"]
    sign_tag(repo, shims, GREEN_TAG, message="deploy\n\n" + "\n".join(lines) + "\n")
    r = _verify(repo, shims, GREEN_TAG)
    _refused(r)
    assert "malformed" not in r.stderr and key in r.stderr and "points at" in r.stderr


def test_hex_a_sha256_repository_verifies_with_64_character_ids(tmp_path, shims):
    repo = tmp_path / "r256"
    repo.mkdir()
    probe = subprocess.run(["git", "-C", str(repo), "init", "-q", "--object-format=sha256", "-b", "main"], capture_output=True, env=_env())
    if probe.returncode != 0:
        pytest.skip("this git cannot make a sha256 repository")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    make_tree(repo, BASE)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c1")
    sign_tag(repo, shims, GREEN_TAG)
    r = _verify(repo, shims, GREEN_TAG)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert all(len(got[k]) == 64 for k in ("tag", "tree", "commit"))


# ---- one vocabulary: the helper's success output, the fixtures, the mod's parser

SAMPLE_REL = {
    "tag": "ab" * 20,
    "tree": "cd" * 20,
    "commit": "ef" * 20,
    "annotation_digest": "0f" * 32,
}
SAMPLE_INSTALLED_DIGEST = "0f" * 32


def _sample_output(state: str) -> str:
    ns = _helper_namespace()
    rel = ns["Release"](SAMPLE_REL["tag"], SAMPLE_REL["tree"], SAMPLE_REL["commit"], state, "sol" if state == "tagged" else None, SAMPLE_REL["annotation_digest"], "dev", "holder-a")
    return ns["format_gate_success"](rel, SAMPLE_INSTALLED_DIGEST)


@pytest.mark.parametrize("state, fixture", [("tagged", "gate-success-tagged.txt"), ("green", "gate-success-green.txt"), ("soak", "gate-success-soak.txt")])
def test_the_gate_success_output_equals_its_fixture_byte_for_byte(state, fixture):
    assert _sample_output(state).encode() == (FIXTURES / fixture).read_bytes()


def test_the_gate_success_output_has_the_keys_the_mod_reads_and_no_others():
    keys = lambda text: [l.split("=", 1)[0] for l in text.splitlines()]
    assert keys(_sample_output("tagged")) == ["ref", "digest", "annotation_digest", "state", "tester", "signer"]
    assert keys(_sample_output("green")) == ["ref", "digest", "annotation_digest", "state", "signer"]
    assert keys(_sample_output("soak")) == ["ref", "digest", "annotation_digest", "state", "signer"]


def _ts_fixture_strings() -> dict[str, bytes]:
    found = re.findall(r"^export const (\w+) = (\".*\")$", TS_FIXTURE.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return {name: json.loads(literal).encode() for name, literal in found}


def test_the_mods_fixture_module_carries_the_same_bytes_as_the_fixture_files():
    """The mod's test harness cannot read a repo file, so hooks/fixture.ts embeds the text; this pins it to the files."""
    got = _ts_fixture_strings()
    assert got == {
        "GATE_TAGGED": (FIXTURES / "gate-success-tagged.txt").read_bytes(),
        "GATE_GREEN": (FIXTURES / "gate-success-green.txt").read_bytes(),
        "GATE_SOAK": (FIXTURES / "gate-success-soak.txt").read_bytes(),
        "REFUSAL_TAGGED_NOT_GREEN": (FIXTURES / "refusal-tagged-not-green.txt").read_bytes(),
    }


# ---- the refusal literal, whole

REFUSAL_STDERR = "selfreload_check: refused: tagged, not green: this release is only taken by the seat its tag annotation names as tester\n"


def test_the_helper_refusal_for_a_base_tag_on_another_seat_is_this_exact_text(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, BASE_TAG, message=annotation(repo, tester="borges"))
    r = _verify(repo, shims, BASE_TAG)
    assert r.returncode == 1
    assert r.stdout == ""
    assert r.stderr == REFUSAL_STDERR
    assert (FIXTURES / "refusal-tagged-not-green.txt").read_bytes() == REFUSAL_STDERR.encode()


# ---- README


def test_the_readme_digest_exclusions_and_the_reconnect_sentence_are_the_rulings_words():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    digest_line = next(l for l in readme.splitlines() if l.startswith("- `digest <root>`"))
    assert "*.pyc" not in digest_line
    assert "every file under a `__pycache__/` directory is outside the binding" in readme
    assert "A `server-stop` row, written by hand or by the mod, is read by nothing" in readme


# ---- item 9: a refusal for a differing tree NAMES the differing paths (paths and hashes only, never content)

SECRET = "SECRET-FILE-CONTENT-DO-NOT-PRINT"


def _entry_lines(stderr: str) -> list[str]:
    return [l for l in stderr.splitlines() if l.startswith("  ") and not l.startswith("  and ")]


def _compare(tmp_path, shims, edit):
    repo = make_repo(tmp_path / "r")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    edit(inst)
    return run("export-and-compare", repo, tree, inst, shims=shims)


def test_item9_an_extra_file_is_named_with_the_tag_side_absent(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: (i / "extra.sh").write_text(SECRET))
    assert r.returncode != 0
    (entry,) = _entry_lines(r.stderr)
    sha = hashlib_sha(SECRET)
    assert entry == f"  extra.sh: tag=absent installed={sha} 644"
    assert SECRET not in r.stderr and SECRET not in r.stdout


def test_item9_a_missing_file_is_named_with_the_installed_side_absent(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: (i / "sub" / "b.py").unlink())
    (entry,) = _entry_lines(r.stderr)
    assert entry == f"  sub/b.py: tag={hashlib_sha('print(1)' + chr(10))} 644 installed=absent"


def test_item9_a_content_change_shows_both_hashes_and_no_content(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: (i / "a.txt").write_text(SECRET))
    (entry,) = _entry_lines(r.stderr)
    assert entry == f"  a.txt: tag={hashlib_sha('alpha' + chr(10))} 644 installed={hashlib_sha(SECRET)} 644"
    assert SECRET not in r.stderr


def test_item9_a_mode_change_shows_both_modes(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: (i / "a.txt").chmod(0o755))
    (entry,) = _entry_lines(r.stderr)
    sha = hashlib_sha("alpha" + chr(10))
    assert entry == f"  a.txt: tag={sha} 644 installed={sha} 755"


def test_item9_25_differences_are_cut_at_20_then_and_5_more_sorted_bytewise(tmp_path, shims):
    def edit(inst):
        for n in range(25):
            (inst / f"x{n:02d}.txt").write_text("x")

    r = _compare(tmp_path, shims, edit)
    entries = _entry_lines(r.stderr)
    assert len(entries) == 20
    assert [e.split(":")[0].strip() for e in entries] == [f"x{n:02d}.txt" for n in range(20)]
    assert r.stderr.rstrip().splitlines()[-1] == "  and 5 more"


def test_item9_exactly_20_differences_print_no_and_more_line(tmp_path, shims):
    def edit(inst):
        for n in range(20):
            (inst / f"y{n:02d}.txt").write_text("y")

    r = _compare(tmp_path, shims, edit)
    assert len(_entry_lines(r.stderr)) == 20 and "more" not in r.stderr


def test_item9_equal_trees_exit_zero_with_no_entries(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: None)
    assert r.returncode == 0 and _entry_lines(r.stderr) == []


def test_item9_the_headline_is_still_the_first_stderr_line(tmp_path, shims):
    r = _compare(tmp_path, shims, lambda i: (i / "extra.sh").write_text("x"))
    assert r.stderr.splitlines()[0] == "selfreload_check: refused: the installed tree differs from the tagged tree"


def hashlib_sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def _diff(a: Path, b: Path):
    return run("diff", a, b)


def _two(tmp_path):
    a = make_tree(tmp_path / "a", BASE)
    b = make_tree(tmp_path / "b", BASE)
    return a, b


def test_item9_diff_of_equal_trees_exits_zero_and_prints_nothing(tmp_path):
    a, b = _two(tmp_path)
    r = _diff(a, b)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


def test_item9_diff_extra_missing_content_and_mode_each_exit_one_and_name_the_path(tmp_path):
    a, b = _two(tmp_path)
    (b / "extra.sh").write_text(SECRET)
    (b / "sub" / "b.py").unlink()
    (b / "a.txt").write_text(SECRET)
    (b / "sub" / "deeper" / "c.md").chmod(0o755)
    r = _diff(a, b)
    assert r.returncode == 1
    lines = r.stdout.splitlines()
    assert [l.split(":")[0] for l in lines] == ["a.txt", "extra.sh", "sub/b.py", "sub/deeper/c.md"]
    assert lines[1] == f"extra.sh: a=absent b={hashlib_sha(SECRET)} 644"
    assert lines[2] == f"sub/b.py: a={hashlib_sha('print(1)' + chr(10))} 644 b=absent"
    assert lines[3].endswith(" 644 b=" + lines[3].split("b=")[1]) and " 755" in lines[3].split("b=")[1]
    assert SECRET not in r.stdout + r.stderr
    assert r.stderr.strip() and "differ" in r.stderr


def test_item9_diff_is_unbounded(tmp_path):
    a, b = _two(tmp_path)
    for n in range(25):
        (b / f"x{n:02d}.txt").write_text("x")
    r = _diff(a, b)
    assert r.returncode == 1 and len(r.stdout.splitlines()) == 25 and "more" not in r.stdout


def test_item9_diff_refuses_on_the_inputs_digest_refuses(tmp_path):
    a, b = _two(tmp_path)
    (b / "link").symlink_to("a.txt")
    for args in ((a, b), (b, a), (a, tmp_path / "nope"), (tmp_path / "nope", a)):
        r = _diff(*args)
        assert r.returncode == 1 and r.stderr.strip() and r.stdout == ""
    f = tmp_path / "f"
    f.write_text("x")
    assert _diff(a, f).returncode == 1
    assert run("diff", a).returncode == 1 and "usage" in run("diff", a).stderr


def test_item9_the_readme_has_one_line_for_diff():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    assert sum(1 for l in readme.splitlines() if l.startswith("- `diff <rootA> <rootB>`")) == 1


# ---- item 10: the engine-written `.claude-plugin/types/` is outside the digest, and nothing else is

MOD_FILES = {
    ".claude-plugin/plugin.json": "{}\n",
    "hooks/hooks.json": "{}\n",
    "hooks/register.ts": "export {}\n",
    "tsconfig.json": "{}\n",
    ".gitignore": "node_modules/\n",
}
ENGINE_TYPES = {".claude-plugin/types/index.d.ts": "declare const x: 1\n", ".claude-plugin/types/claude-code.d.ts": "declare const y: 2\n"}


def test_item10_the_engine_written_types_directory_is_not_in_the_digest(tmp_path):
    without = make_tree(tmp_path / "a", MOD_FILES)
    with_types = make_tree(tmp_path / "b", {**MOD_FILES, **ENGINE_TYPES})
    assert digest_of(without) == digest_of(with_types)


def test_item10_the_exclusion_holds_at_any_depth_and_for_nested_content(tmp_path):
    without = make_tree(tmp_path / "a", {**MOD_FILES, "pkgs/m/f.txt": "1"})
    with_types = make_tree(tmp_path / "b", {**MOD_FILES, "pkgs/m/f.txt": "1", "pkgs/m/.claude-plugin/types/deep/x.d.ts": "1", **ENGINE_TYPES})
    assert digest_of(without) == digest_of(with_types)


def test_item10_tsconfig_and_gitignore_stay_in_the_digest(tmp_path):
    a = make_tree(tmp_path / "a", MOD_FILES)
    for name in ("tsconfig.json", ".gitignore"):
        b = make_tree(tmp_path / f"b-{name}", MOD_FILES)
        (b / name).write_text("changed\n")
        assert digest_of(a) != digest_of(b), name


def test_item10_the_manifest_beside_the_types_directory_still_counts(tmp_path):
    a = make_tree(tmp_path / "a", {**MOD_FILES, **ENGINE_TYPES})
    b = make_tree(tmp_path / "b", {**MOD_FILES, **ENGINE_TYPES})
    (b / ".claude-plugin" / "plugin.json").write_text('{"x": 1}\n')
    assert digest_of(a) != digest_of(b)


def test_item10_a_types_directory_under_any_other_parent_counts(tmp_path):
    a = make_tree(tmp_path / "a", MOD_FILES)
    for rel in ("x/types/a.ts", "types/a.ts", ".claude-plugin/sub/types/a.ts", "types/.claude-plugin/a.ts"):
        b = make_tree(tmp_path / f"b-{rel.replace('/', '_')}", {**MOD_FILES, rel: "1"})
        assert digest_of(a) != digest_of(b), rel


def test_item10_dot_claude_still_counts(tmp_path):
    a = make_tree(tmp_path / "a", MOD_FILES)
    b = make_tree(tmp_path / "b", {**MOD_FILES, ".claude/settings.json": "{}\n"})
    assert digest_of(a) != digest_of(b)


def test_item10_a_regular_file_named_types_inside_claude_plugin_counts(tmp_path):
    """DECISION: counted (not refused). Only a DIRECTORY named `types` is the engine's, so a file of that name is content."""
    a = make_tree(tmp_path / "a", MOD_FILES)
    b = make_tree(tmp_path / "b", {**MOD_FILES, ".claude-plugin/types": "not a directory\n"})
    assert digest_of(a) != digest_of(b)


def test_item10_a_symlink_named_types_inside_claude_plugin_still_refuses(tmp_path):
    root = make_tree(tmp_path / "a", MOD_FILES)
    (root / ".claude-plugin" / "types").symlink_to("../hooks")
    _refused(run("digest", root))


def test_item10_export_and_compare_and_diff_ignore_it_too(tmp_path, shims):
    repo = make_repo(tmp_path / "r", MOD_FILES)
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    inst = _installed_copy(repo, tmp_path / "inst")
    make_tree(inst, ENGINE_TYPES)
    assert run("export-and-compare", repo, tree, inst, shims=shims).returncode == 0
    clean = _installed_copy(repo, tmp_path / "clean")
    r = run("diff", clean, inst)
    assert r.returncode == 0 and r.stdout == ""


# ------------------------------------------------------------------ #4327 PR B: tier, fingerprint regex, VALIDSIG field, the wired gate

TIERS = ("essential", "convenience", "dev")


@pytest.mark.parametrize("name", BOTH)
def test_tier_a_missing_tier_refuses(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), tier=None))
    r = _verify(repo, shims, name)
    _refused(r)
    assert "missing tier line" in r.stderr


@pytest.mark.parametrize("bad", ["", "Dev", "DEV", "developer", "essential ", "dev,essential", "all", "0"])
@pytest.mark.parametrize("name", BOTH)
def test_tier_an_invalid_value_refuses(tmp_path, shims, name, bad):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), tier=bad))
    r = _verify(repo, shims, name)
    _refused(r)
    assert "malformed tier line" in r.stderr


@pytest.mark.parametrize("name", BOTH)
def test_tier_a_duplicate_refuses_even_with_the_same_value(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), extra=("tier: dev",)))
    r = _verify(repo, shims, name)
    _refused(r)
    assert "duplicate key tier" in r.stderr


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("name", BOTH)
def test_tier_each_valid_value_is_accepted_and_rides_on_the_release(tmp_path, shims, name, tier, monkeypatch):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name, message=annotation(repo, tester=_tester_for(name), tier=tier))
    r = _verify(repo, shims, name)
    assert r.returncode == 0, r.stderr
    assert "tier" not in tag_line(r), "the CLI's printed keys are unchanged"
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FPR", FPR)
    rel = _helper_namespace()["verify_tag"](str(repo), name, KEY_A, os.environ["ENGRAM_HOME"])
    assert rel.tier == tier


def test_tier_an_unknown_other_key_is_still_ignored(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG, message=annotation(repo, tester=None, extra=("tiers: nonsense",)))
    assert _verify(repo, shims, GREEN_TAG).returncode == 0


@pytest.mark.parametrize("length", [39, 41, 63, 65])
def test_regex_a_fingerprint_of_the_wrong_length_refuses(tmp_path, shims, length):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = run("verify-tag", repo, GREEN_TAG, "A" * length + "=holder-a", shims=shims, env={"FAKE_FPR": "A" * length})
    _refused(r)
    assert "not a hex key fingerprint" in r.stderr


@pytest.mark.parametrize("length", [40, 64])
def test_regex_a_fingerprint_of_40_or_64_hex_is_accepted(tmp_path, shims, length):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = run("verify-tag", repo, GREEN_TAG, "A" * length + "=holder-a", shims=shims, env={"FAKE_FPR": "A" * length})
    assert r.returncode == 0, r.stderr


def test_validsig_the_primary_fingerprint_is_what_the_pin_matches(tmp_path, shims):
    """(i) The signature was made by a subkey (VALIDSIG field 1); the pin is the primary (the last field): accepted."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = run("verify-tag", repo, GREEN_TAG, PIN_A, shims=shims, env={"FAKE_SUBFPR": OTHER_FPR})
    assert r.returncode == 0, r.stderr


def test_validsig_a_signing_subkeys_fingerprint_does_not_verify(tmp_path, shims):
    """(ii) The pin is the signing subkey's fingerprint (VALIDSIG field 1): refused as not a good signature."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, GREEN_TAG)
    r = run("verify-tag", repo, GREEN_TAG, PIN_B, shims=shims, env={"FAKE_SUBFPR": OTHER_FPR})
    _refused(r)
    assert "not a good signature by a pinned key" in r.stderr


# ---- the gate, in process (the CLI has no way to pass a fingerprint, so the cells call run_gate)


class Seat:
    """A seat home with an installed root, a configured clone holding a signed tag, and a deploy record."""

    def __init__(self, tmp_path, shims, tag, record, config, tier, signed_tier, tester):
        self.tag = tag
        self.home = write_seat_config(tmp_path / "gate-seat", None)
        self.root = self.home / "marketplace" / "plugins" / "engram"
        # The installed tree holds the mod folder with its helper, as the installer lays it; the digest covers it.
        self.mod = self.root / "tools" / "engram-selfreload"
        self.helper = self.mod / "bin" / "selfreload_check.py"
        make_tree(
            self.root,
            {
                "mod/a.txt": "alpha\n",
                "mod/b.py": "print(1)\n",
                ".engram-build-manifest.json": json.dumps({"tier": tier}),
                "tools/engram-selfreload/bin/selfreload_check.py": _rewrite_pin(HELPER.read_text(), CLI_PIN_LITERAL),
            },
        )
        self.ns = _helper_namespace(str(self.helper))
        self.digest = digest_of(self.root)
        self.repo = make_repo(tmp_path / "clone")
        sign_tag(self.repo, shims, tag, message=annotation(self.repo, tester=tester, digest=self.digest, tier=signed_tier))
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        rec = {"alpha_tag": tag, "alpha_sha": self.sha[:12], "alpha_dirty": "clean", **record}
        (self.home / ".deployed-version").write_text("".join(f"{k}={v}\n" for k, v in rec.items() if v is not None), encoding="utf-8")
        cfg = {"agent_name": "sol", "selfreload_source_clone": str(self.repo), **config}
        (self.home / "config.json").write_text(json.dumps({k: v for k, v in cfg.items() if v is not None}), encoding="utf-8")

    def gate(self, step="update", fingerprint=KEY_A, home="default", mod_root="default"):
        return self.ns["run_gate"](step, str(self.home) if home == "default" else home, fingerprint, str(self.mod) if mod_root == "default" else mod_root)

    def install_helper(self, text: str) -> Path:
        """Put `text` at the helper's installed position (a CLI cell runs that file) and return the path."""
        self.helper.write_text(text)
        return self.helper


@pytest.fixture
def make_seat(tmp_path, shims, monkeypatch):
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FPR", FPR)
    built = []

    def build(tag=BASE_TAG, record=None, config=None, tier="dev", signed_tier="dev", tester="sol"):
        # one seat per call: a second call in one cell gets its own directories
        n = len(built)
        built.append(n)
        sub = tmp_path / f"seat{n}"
        sub.mkdir()
        return Seat(sub, shims, tag, record or {}, config or {}, tier, signed_tier, tester)

    return build


def _refusal(seat, match, **kw):
    with pytest.raises(seat.ns["Refused"]) as info:
        seat.gate(**kw)
    assert match in str(info.value), str(info.value)
    return str(info.value)


def test_run_gate_success_prints_the_five_lines_and_digest_is_the_installed_trees(make_seat):
    seat = make_seat()
    out = seat.gate()
    lines = out.splitlines()
    assert [l.split("=", 1)[0] for l in lines] == ["ref", "digest", "annotation_digest", "state", "tester", "signer"]
    got = dict(l.split("=", 1) for l in lines)
    assert got["ref"] == _git(seat.repo, "rev-parse", f"refs/tags/{BASE_TAG}")
    assert got["digest"] == seat.ns["tree_digest"](str(seat.root)) == seat.digest
    assert got["annotation_digest"] == seat.digest
    assert got["state"] == "tagged" and got["tester"] == "sol"


def test_run_gate_the_reload_step_passes_too(make_seat):
    assert make_seat().gate("reload").startswith("ref=")


def test_run_gate_step1_an_empty_pin_refuses_first_whatever_else_is_wrong(make_seat):
    seat = make_seat()
    for home in (None, "relative/dir", str(seat.home / "nope")):
        _refusal(seat, "no pinned release key is set: update and reload are refused", fingerprint={}, home=home)


def test_run_gate_step2_the_seat_home_must_be_given_absolute_and_exist(make_seat):
    seat = make_seat()
    _refusal(seat, "seat home is not an absolute path", home="relative/dir")
    _refusal(seat, "seat home does not exist", home=str(seat.home / "nope"))
    _refusal(seat, "seat home does not exist", home=str(seat.home / "config.json"))
    _refusal(seat, "--seat-home", home=None)


def test_run_gate_step3_a_missing_record_refuses(make_seat):
    seat = make_seat()
    (seat.home / ".deployed-version").unlink()
    _refusal(seat, "deploy record is missing or unreadable")


def test_run_gate_step3_an_unreadable_record_refuses(make_seat):
    seat = make_seat()
    (seat.home / ".deployed-version").write_bytes(b"\xff\xfe\x00 not utf-8 \xff")
    _refusal(seat, "deploy record is missing or unreadable")


@pytest.mark.parametrize(
    "record, match",
    [
        ({"alpha_tag": None}, "alpha_tag is missing"),
        ({"alpha_tag": "none"}, "alpha_tag is none"),
        ({"alpha_sha": None}, "alpha_sha is missing"),
        ({"alpha_sha": "abc123"}, "alpha_sha is not 7 to 40 hex"),
        ({"alpha_sha": "a" * 41}, "alpha_sha is not 7 to 40 hex"),
        ({"alpha_sha": "xyz1234"}, "alpha_sha is not 7 to 40 hex: 'xyz1234'"),
        ({"alpha_sha": "z" * 200}, "alpha_sha is not 7 to 40 hex: '" + "z" * 64 + "'"),
        ({"alpha_dirty": None}, "alpha_dirty is not clean"),
        ({"alpha_dirty": "dirty"}, "alpha_dirty is not clean"),
        ({"alpha_dirty": "Clean"}, "alpha_dirty is not clean"),
    ],
)
def test_run_gate_step3_each_bad_record_field_has_its_own_reason(make_seat, record, match):
    _refusal(make_seat(record=record), match)


def test_run_gate_step3_a_repeated_record_key_refuses(make_seat):
    seat = make_seat()
    with open(seat.home / ".deployed-version", "a", encoding="utf-8") as fh:
        fh.write("alpha_dirty=clean\n")
    _refusal(seat, "alpha_dirty appears more than once")


def test_run_gate_step4_the_clone_key_is_required_a_string_absolute_and_a_repository(make_seat, tmp_path):
    for config, match in [
        ({"selfreload_source_clone": None}, "selfreload_source_clone is not set"),
        ({"selfreload_source_clone": 7}, "selfreload_source_clone is not a string"),
        ({"selfreload_source_clone": ""}, "selfreload_source_clone is empty"),
        ({"selfreload_source_clone": "clone"}, "selfreload_source_clone is not an absolute path"),
        ({"selfreload_source_clone": str(tmp_path / "no-such-dir")}, "selfreload_source_clone is not a git repository"),
    ]:
        _refusal(make_seat(config=config), match)


def test_run_gate_step4_a_plain_directory_is_not_a_repository(make_seat, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    _refusal(make_seat(config={"selfreload_source_clone": str(plain)}), "selfreload_source_clone is not a git repository")


def test_run_gate_step4_a_config_that_is_not_an_object_refuses_with_its_own_reason(make_seat):
    seat = make_seat()
    (seat.home / "config.json").write_text('["selfreload_source_clone"]')
    _refusal(seat, "config.json is not a JSON object")


def test_run_gate_step4_a_missing_or_unparseable_config_refuses(make_seat):
    seat = make_seat()
    (seat.home / "config.json").write_text("{ not json")
    _refusal(seat, "config.json is missing or unreadable")
    (seat.home / "config.json").unlink()
    _refusal(seat, "config.json is missing or unreadable")


def test_run_gate_step5_a_tag_that_is_not_in_the_configured_clone_says_so(make_seat):
    seat = make_seat()
    _git(seat.repo, "tag", "-d", BASE_TAG)
    _refusal(seat, f"tag {BASE_TAG} not found in the repository")


def test_run_gate_step5_the_signature_refusals_pass_through(make_seat):
    seat = make_seat()
    _refusal(seat, "not a good signature by a pinned key", fingerprint={OTHER_FPR: "holder-b"})


def test_run_gate_step6_a_signed_commit_that_differs_from_the_record_refuses(make_seat):
    seat = make_seat()
    flipped = ("0" if seat.sha[0] != "0" else "1") + seat.sha[1:12]
    (seat.home / ".deployed-version").write_text(f"alpha_tag={BASE_TAG}\nalpha_sha={flipped}\nalpha_dirty=clean\n")
    _refusal(seat, "signed commit differs from the installed record")


def test_run_gate_step6_an_upper_case_alpha_sha_still_matches(make_seat):
    seat = make_seat()
    (seat.home / ".deployed-version").write_text(f"alpha_tag={BASE_TAG}\nalpha_sha={seat.sha[:12].upper()}\nalpha_dirty=clean\n")
    assert seat.gate().startswith("ref=")


def test_run_gate_step7_a_missing_or_unreadable_manifest_refuses(make_seat):
    seat = make_seat()
    manifest = seat.root / ".engram-build-manifest.json"
    manifest.write_text("{ not json")
    _refusal(seat, "build manifest is missing or unreadable")
    manifest.unlink()
    _refusal(seat, "build manifest is missing or unreadable")


def test_run_gate_step7_a_manifest_without_a_tier_refuses(make_seat):
    seat = make_seat()
    (seat.root / ".engram-build-manifest.json").write_text("{}")
    _refusal(seat, "build manifest has no tier")


def test_run_gate_step7_a_different_tier_refuses_naming_both(make_seat):
    seat = make_seat(tier="dev", signed_tier="essential")
    _refusal(seat, "installed tier dev, signed tier essential")


def test_run_gate_step8_a_changed_tree_refuses_with_both_digests_and_no_paths(make_seat):
    seat = make_seat()
    (seat.root / "mod" / "a.txt").write_text("tampered\n")
    now = seat.ns["tree_digest"](str(seat.root))
    why = _refusal(seat, "the installed tree differs from the signed digest")
    assert now in why and seat.digest in why
    assert "a.txt" not in why and "mod/" not in why, "the signed side is one digest: no path can be named"


# ---- the gate on the command line

CLI_PIN_LITERAL = '{"' + FPR + '": "holder-a"}'
CLI_PIN = "PINNED_KEYS: dict[str, str] = " + CLI_PIN_LITERAL


def _rewrite_pin(text: str, literal: str) -> str:
    """Replace the PINNED_KEYS assignment with `literal`, whatever its current value.

    The shipped pin is no longer `{}`, so a regex anchored on the empty literal matches nothing; anchor on
    the assignment and consume the whole brace-delimited literal (it is multi-line once a key is pinned),
    then require exactly one substitution — a silent no-op would pass the cells that depend on the rewrite.
    """
    new, count = re.subn(r"^PINNED_KEYS: dict\[str, str\] = \{[^{}]*\}", lambda m: f"PINNED_KEYS: dict[str, str] = {literal}", text, flags=re.MULTILINE)
    assert count == 1, f"expected exactly one PINNED_KEYS assignment, rewrote {count}"
    return new


def _pinned_helper(tmp_path: Path) -> Path:
    pinned = tmp_path / "pinned_check.py"
    pinned.write_text(_rewrite_pin(HELPER.read_text(), '{"%s": "holder-a"}' % FPR))
    assert CLI_PIN in pinned.read_text()
    return pinned


def _cli(pinned: Path, shims: Path, *args: str) -> subprocess.CompletedProcess:
    env = _env()
    env["PATH"] = f"{shims}{os.pathsep}{env['PATH']}"
    return subprocess.run([sys.executable, str(pinned), "gate", *args], capture_output=True, text=True, env=env, timeout=60)


def test_cli_gate_without_seat_home_refuses_as_usage(tmp_path, shims):
    pinned = _pinned_helper(tmp_path)
    for step in ("update", "reload"):
        r = _cli(pinned, shims, step)
        assert r.returncode == 1 and r.stdout == ""
        assert "usage" in r.stderr and "--seat-home" in r.stderr


def test_cli_gate_has_no_way_to_pass_a_fingerprint(make_seat, tmp_path, shims):
    seat = make_seat()
    pinned = seat.helper
    home = str(seat.home)
    for args in (
        ["update", "--seat-home", home, "--fingerprint", OTHER_FPR],
        ["update", "--seat-home", home, OTHER_FPR],
        ["update", "--fingerprint", OTHER_FPR, "--seat-home", home],
        ["update", OTHER_FPR, "--seat-home", home],
        ["update", "--seat-home"],
        ["update", "--seat-home", home, "--seat-home", home],
    ):
        r = _cli(pinned, shims, *args)
        assert r.returncode == 1 and r.stdout == "", args
        assert "usage" in r.stderr, (args, r.stderr)


def test_cli_gate_with_the_pin_set_and_a_good_seat_prints_the_five_lines(make_seat, tmp_path, shims):
    seat = make_seat()
    r = _cli(seat.helper, shims, "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod))
    assert r.returncode == 0, r.stderr
    assert [l.split("=", 1)[0] for l in r.stdout.splitlines()] == ["ref", "digest", "annotation_digest", "state", "tester", "signer"]


# Removed-test: tests/test_selfreload_check_4327.py::test_cli_gate_with_the_shipped_empty_pin_still_refuses_with_a_seat_home — renamed to test_cli_gate_with_an_explicitly_empty_pin_still_refuses_with_a_seat_home: the shipped pin is now the two holder keys, so C2 is asserted against a scratch copy set back to `{}`.
def test_cli_gate_with_an_explicitly_empty_pin_still_refuses_with_a_seat_home(make_seat, tmp_path, shims):
    # The shipped pin is the two holder keys now; C2 is asserted against a scratch copy set back to `{}`.
    seat = make_seat()
    r = _cli(seat.install_helper(_rewrite_pin(HELPER.read_text(), "{}")), shims, "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod))
    assert r.returncode == 1 and r.stdout == ""
    assert "no pinned release key is set" in r.stderr


# ------------------------------------------------------------------ #4327: two release-key holders

HOLDER_A, HOLDER_B = "holder-a", "holder-b"
PIN_AB = f"{FPR}={HOLDER_A},{OTHER_FPR}={HOLDER_B}"  # verify-tag's pin argument: comma-separated <fingerprint>=<holder>
THIRD = "C" * 40


def _signed(tmp_path, shims, name, *, tester="sol"):
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, name, message=annotation(repo, tester=tester if name == BASE_TAG else None))
    return repo


def _verify_pin(repo, name, pin, *, signer, home=None, shims):
    """verify-tag with `pin`; the fake gpg reports the tag as signed by the primary key `signer`."""
    args = ["verify-tag", repo, name, pin]
    if home is not None:
        args += ["--seat-home", home]
    return run(*args, shims=shims, env={"FAKE_FPR": signer})


def test_two_keys_a_tag_signed_outside_the_set_refuses_and_the_same_tag_passes_once_the_key_is_in(tmp_path, shims):
    repo = _signed(tmp_path, shims, GREEN_TAG)
    r = _verify_pin(repo, GREEN_TAG, PIN_AB, signer=THIRD, shims=shims)
    _refused(r)
    assert "not a good signature by a pinned key" in r.stderr
    ok = _verify_pin(repo, GREEN_TAG, PIN_AB + f",{THIRD}=holder-c", signer=THIRD, shims=shims)  # control
    assert ok.returncode == 0, ok.stderr
    assert tag_line(ok)["signer"] == "holder-c"


@pytest.mark.parametrize("signer, holder, other", [(FPR, HOLDER_A, OTHER_FPR), (OTHER_FPR, HOLDER_B, FPR)])
def test_two_keys_either_signature_verifies_and_the_output_names_the_holder(tmp_path, shims, signer, holder, other):
    repo = _signed(tmp_path, shims, GREEN_TAG)
    r = _verify_pin(repo, GREEN_TAG, PIN_AB.lower(), signer=signer, shims=shims)  # a lower-case pin still matches
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["signer"] == holder
    assert r.stdout.count("signer=") == 1 and signer not in r.stdout
    only_other = _verify_pin(repo, GREEN_TAG, f"{other}=x-seat", signer=signer, shims=shims)  # control: the signer's key removed
    _refused(only_other)
    assert "signature is not a good signature by a pinned key" in only_other.stderr


def test_two_keys_a_one_entry_pin_works(tmp_path, shims):
    repo = _signed(tmp_path, shims, GREEN_TAG)
    r = _verify_pin(repo, GREEN_TAG, f"{OTHER_FPR}={HOLDER_B}", signer=OTHER_FPR, shims=shims)
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["signer"] == HOLDER_B


def test_two_keys_own_seat_rule_a_tag_signed_by_a_holder_naming_that_holder_refuses(tmp_path, shims):
    repo = _signed(tmp_path, shims, BASE_TAG, tester=HOLDER_A)
    for home in (None, _seat(tmp_path, {"agent_name": HOLDER_A}), _seat(tmp_path / "x", {"agent_name": "sol"})):
        r = _verify_pin(repo, BASE_TAG, PIN_AB, signer=FPR, home=home, shims=shims)
        _refused(r)
        assert f"the key that signed is holder {HOLDER_A}, and the tag names {HOLDER_A} as tester: refused" in r.stderr, (home, r.stderr)
        assert r.stdout == ""


def test_two_keys_own_seat_rule_control_the_same_tag_naming_the_other_holder_verifies_on_that_seat(tmp_path, shims):
    repo = _signed(tmp_path, shims, BASE_TAG, tester=HOLDER_B)
    home = _seat(tmp_path, {"agent_name": HOLDER_B})
    r = _verify_pin(repo, BASE_TAG, PIN_AB, signer=FPR, home=home, shims=shims)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert got["tester"] == HOLDER_B and got["signer"] == HOLDER_A
    other = _signed(tmp_path / "y", shims, BASE_TAG, tester="Holder-A")  # exact, case-sensitive: a different name is a different seat
    assert _verify_pin(other, BASE_TAG, PIN_AB, signer=FPR, home=_seat(tmp_path / "z", {"agent_name": "Holder-A"}), shims=shims).returncode == 0


def test_two_keys_green_has_no_tester_so_the_holder_may_sign_and_take_it(tmp_path, shims):
    repo = _signed(tmp_path, shims, GREEN_TAG)
    assert _verify_pin(repo, GREEN_TAG, PIN_AB, signer=FPR, home=_seat(tmp_path, {"agent_name": HOLDER_A}), shims=shims).returncode == 0


@pytest.mark.parametrize(
    "pin",
    [
        f"{FPR}={HOLDER_A},{'D' * 39}={HOLDER_B}",  # malformed fingerprint
        f"{FPR}={HOLDER_A},nothex={HOLDER_B}",
        f"{FPR}={HOLDER_A},{OTHER_FPR}",  # no holder
        f"{FPR}={HOLDER_A},",  # empty entry
        f"{FPR}={HOLDER_A},,{OTHER_FPR}={HOLDER_B}",
        f"{FPR}=bad seat",  # a holder the annotation's tester line could not carry
        f"{FPR}=zephyr=x",  # two '=': the holder would contain '='
        f"{FPR}=",
        f"{FPR}={HOLDER_A},{FPR.lower()}={HOLDER_B}",  # the same fingerprint twice, case-normalized
        f"{FPR}={HOLDER_A},{FPR}={HOLDER_A}",
    ],
)
def test_two_keys_a_malformed_pin_entry_refuses_even_when_another_entry_would_verify(tmp_path, shims, pin):
    repo = _signed(tmp_path, shims, GREEN_TAG)
    r = _verify_pin(repo, GREEN_TAG, pin, signer=FPR, shims=shims)
    _refused(r)


def test_two_keys_a_holder_that_fails_the_tester_pattern_refuses_at_validation(tmp_path, shims):
    """Condition 5 compares exact strings: a pin vocabulary looser than the tester's would let a mismatch pass as a
    cross-seat signature. The holder must be a name a tester line could carry."""
    repo = _signed(tmp_path, shims, GREEN_TAG)
    r = _verify_pin(repo, GREEN_TAG, f"{FPR}=has space", signer=FPR, shims=shims)
    _refused(r)
    assert "not a seat name" in r.stderr


def test_two_keys_a_malformed_mapping_refuses_in_process(tmp_path, shims, monkeypatch):
    ns = _helper_namespace()
    repo = _signed(tmp_path, shims, GREEN_TAG)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FPR", FPR)
    for bad in ({}, {"zz": "x"}, {FPR: "bad seat"}, {FPR: HOLDER_A, "E" * 41: HOLDER_B}, {FPR: 7}, [(FPR, HOLDER_A), (FPR.lower(), HOLDER_B)]):
        with pytest.raises(ns["Refused"]):
            ns["verify_tag"](str(repo), GREEN_TAG, bad, None)
    assert ns["verify_tag"](str(repo), GREEN_TAG, KEYS_AB, None).signer == HOLDER_A


def _helper_with_pin(tmp_path: Path, pin_literal: str) -> Path:
    bad = tmp_path / "badpin_check.py"
    text = _rewrite_pin(HELPER.read_text(), pin_literal)
    assert f"PINNED_KEYS: dict[str, str] = {pin_literal}" in text
    bad.write_text(text)
    return bad


def test_two_keys_a_malformed_module_pin_leaves_digest_green_and_refuses_verify_tag_and_gate(tmp_path, shims, make_seat):
    bad = _helper_with_pin(tmp_path, '{"nothex": "holder-a", "%s": "bad seat"}' % FPR)
    tree = make_tree(tmp_path / "t", BASE)
    env = _env()
    env["PATH"] = f"{shims}{os.pathsep}{env['PATH']}"
    d = subprocess.run([sys.executable, str(bad), "digest", str(tree)], capture_output=True, text=True, env=env, timeout=60)
    assert d.returncode == 0 and HEX64.fullmatch(d.stdout.strip()), d.stderr  # the build path survives a bad pin
    seat = make_seat()
    g = subprocess.run([sys.executable, str(bad), "gate", "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod)], capture_output=True, text=True, env=env, timeout=60)
    assert g.returncode == 1 and g.stdout == "" and "hex key fingerprint" in g.stderr
    # verify-tag takes the pin as its argument: the same malformed shape refuses there
    repo = _signed(tmp_path / "v", shims, GREEN_TAG)
    _refused(_verify_pin(repo, GREEN_TAG, f"nothex={HOLDER_A},{FPR}=bad seat", signer=FPR, shims=shims))


def test_two_keys_an_empty_pin_refuses_first_in_the_gate_before_the_seat_home_and_record(make_seat):
    seat = make_seat(record={"alpha_tag": None})
    for home in (None, "relative/dir", str(seat.home / "nope"), "default"):
        _refusal(seat, "no pinned release key is set", fingerprint={}, home=home)


def test_two_keys_the_gate_applies_the_own_seat_rule_and_prints_the_holder_as_the_last_line(make_seat, monkeypatch):
    seat = make_seat(tester=HOLDER_B)
    monkeypatch.setenv("FAKE_FPR", OTHER_FPR)  # holder-b's key signs a release that names holder-b as tester
    _refusal(seat, f"the key that signed is holder {HOLDER_B}, and the tag names {HOLDER_B} as tester: refused", fingerprint=KEYS_AB)
    monkeypatch.setenv("FAKE_FPR", FPR)  # holder-a signs: accepted on the tester's seat
    cfg = json.loads((seat.home / "config.json").read_text())
    (seat.home / "config.json").write_text(json.dumps({**cfg, "agent_name": HOLDER_B}))
    out = seat.gate(fingerprint=KEYS_AB)
    assert out.splitlines()[-1] == f"signer={HOLDER_A}" and out.count("signer=") == 1


def test_two_keys_the_helper_has_no_old_single_pin_left():
    text = HELPER.read_text()
    assert "PINNED_FINGERPRINT" not in text
    assert "pinned fingerprint" not in text


# ------------------------------------------------------------------ #4327: the helper and the mod must be the installed tree's own
# (first live step on the tester seat, 2026-12-13: the harness recorded the mod's root as a cache copy, so the helper
# that judged the tree was a file outside the digested tree)


def _real(path) -> str:
    return os.path.realpath(str(path))


def test_root_a_helper_that_does_not_run_from_the_installed_tree_refuses_and_names_both_paths(make_seat):
    seat = make_seat()
    seat.ns = _helper_namespace()  # `__file__` is the repo's copy, not the seat's installed one
    msg = _refusal(seat, "the helper runs from")
    assert _real(HELPER) in msg and _real(seat.helper) in msg


def test_root_a_mod_root_that_is_not_the_installed_mod_folder_refuses_and_names_both_paths(make_seat, tmp_path):
    seat = make_seat()
    cache = make_tree(tmp_path / "cache" / "engram-selfreload", {"bin/selfreload_check.py": "# a copy\n"})
    msg = _refusal(seat, "the mod runs from", mod_root=str(cache))
    assert _real(cache) in msg and _real(seat.mod) in msg


def test_root_no_mod_root_refuses_as_usage_and_a_relative_one_refuses(make_seat):
    seat = make_seat()
    assert "--mod-root" in _refusal(seat, "no mod root was given", mod_root=None)
    _refusal(seat, "the mod root is not an absolute path", mod_root="relative/dir")


def test_root_only_the_installed_mod_folder_itself_is_the_mod_root(make_seat):
    """Neighbours of the right answer: a name that merely starts with it, a folder inside it, the folder above it."""
    seat = make_seat()
    for bad in (str(seat.mod) + "-copy", str(seat.mod / "bin"), str(seat.mod.parent)):
        _refusal(seat, "the mod runs from", mod_root=bad)


def test_root_only_the_helper_file_at_the_installed_position_is_the_helper(make_seat):
    seat = make_seat()
    for name in ("selfreload_check.py.bak", "other.py"):
        seat.ns = _helper_namespace(str(seat.helper.parent / name))
        _refusal(seat, "the helper runs from")
    seat.ns = _helper_namespace(str(seat.mod / "selfreload_check.py"))  # right folder tree, wrong level
    _refusal(seat, "the helper runs from")


def test_root_a_symlink_that_resolves_to_the_installed_mod_folder_passes(make_seat, tmp_path):
    seat = make_seat()
    link = tmp_path / "linked-mod"
    link.symlink_to(seat.mod)
    assert seat.gate(mod_root=str(link)).startswith("ref=")


def test_root_the_position_checks_follow_the_seat_home_checks_and_precede_the_deploy_record(make_seat, tmp_path):
    seat = make_seat(record={"alpha_tag": None})  # a record the gate would refuse at step 3
    other = make_tree(tmp_path / "elsewhere", {"x": "x"})
    _refusal(seat, "the mod runs from", mod_root=str(other))
    seat.ns = _helper_namespace()
    _refusal(seat, "the helper runs from")
    # a record the gate cannot even read is refused after the position, not before it
    (seat.home / ".deployed-version").unlink()
    _refusal(seat, "the helper runs from")
    seat.ns = _helper_namespace(str(seat.helper))
    _refusal(seat, "the mod runs from", mod_root=str(other))
    # the seat home is checked first, whatever the roots say
    _refusal(seat, "seat home is not an absolute path", home="relative/dir", mod_root=str(other))
    # and an empty pin is still first of all
    _refusal(seat, "no pinned release key is set", fingerprint={}, mod_root=str(other))


def test_root_the_digest_commands_do_not_look_at_the_position(tmp_path):
    tree = make_tree(tmp_path / "t", {"a": "a"})
    r = run("digest", tree)  # run from the repo's copy, which is in no seat's installed tree
    assert r.returncode == 0 and HEX64.fullmatch(r.stdout.strip())


def test_cli_gate_takes_a_mod_root_and_a_seat_that_holds_both_passes(make_seat, shims):
    seat = make_seat()
    r = _cli(seat.helper, shims, "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod))
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0].startswith("ref=")


def test_cli_gate_without_a_mod_root_refuses_as_usage(make_seat, shims):
    seat = make_seat()
    r = _cli(seat.helper, shims, "update", "--seat-home", str(seat.home))
    assert r.returncode == 1 and r.stdout == ""
    assert "no mod root was given" in r.stderr and "--mod-root" in r.stderr


def test_cli_gate_the_argument_shape_is_fixed(make_seat, shims):
    seat = make_seat()
    home, mod = str(seat.home), str(seat.mod)
    for args in (
        ["update", "--mod-root", mod, "--seat-home", home],
        ["update", "--seat-home", home, "--mod-root"],
        ["update", "--seat-home", home, "--mod-root", mod, "--mod-root", mod],
        ["update", "--seat-home", home, "--mod-root", mod, OTHER_FPR],
        ["update", "--mod-root", mod],
    ):
        r = _cli(seat.helper, shims, *args)
        assert r.returncode == 1 and r.stdout == "", args
        assert "usage" in r.stderr, (args, r.stderr)


def test_cli_gate_from_a_copy_outside_the_installed_tree_refuses_and_names_both_paths(make_seat, tmp_path, shims):
    seat = make_seat()
    copy = tmp_path / "cache-copy" / "selfreload_check.py"
    copy.parent.mkdir()
    copy.write_text(seat.helper.read_text())
    r = _cli(copy, shims, "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod))
    assert r.returncode == 1 and r.stdout == ""
    assert "the helper runs from" in r.stderr and _real(copy) in r.stderr and _real(seat.helper) in r.stderr


def test_cli_gate_with_the_mod_root_of_a_cache_copy_refuses_and_names_both_paths(make_seat, tmp_path, shims):
    seat = make_seat()
    cache = make_tree(tmp_path / "plugins-cache" / "engram-selfreload", {"bin/selfreload_check.py": seat.helper.read_text()})
    r = _cli(seat.helper, shims, "update", "--seat-home", str(seat.home), "--mod-root", str(cache))
    assert r.returncode == 1 and r.stdout == ""
    assert "the mod runs from" in r.stderr and _real(cache) in r.stderr and _real(seat.mod) in r.stderr


def test_root_the_readme_states_the_rule_and_the_new_argument():
    readme = (MOD / "README.md").read_text()
    assert "--mod-root" in readme
    assert "installed plugin tree" in readme and "never from the folder the harness loaded the mod from" in readme


# ---- #5248: the deploy record's alpha_tag is the comma-joined set the installer writes; the gate reads the set

SET_GREEN = "deploy/2026-12-14-green"
SET_BASE = "deploy/2026-12-13"  # a base of ANOTHER date than SET_GREEN: the same-date pair is accepted since #5256


@pytest.mark.parametrize(
    "raw",
    [
        f"{SET_GREEN},v0.5.8,v0.5.8-rc3",  # deploy tag first
        f"v0.5.8,{SET_GREEN},v0.5.8-rc3",  # in the middle
        f"v0.5.8,v0.5.8-rc3,{SET_GREEN}",  # last
        f"{SET_GREEN}, v0.5.8",  # a space after the comma (T5)
        f" {SET_GREEN} ,, v0.5.8 ,",  # whitespace and empty parts are dropped
    ],
)
def test_5248_t1_t5_the_one_deploy_tag_in_the_set_is_selected_whatever_its_place(make_seat, raw):
    assert make_seat().ns["select_deploy_tag"](raw) == SET_GREEN


@pytest.mark.parametrize("name", [BASE_TAG, GREEN_TAG])
def test_5248_a_single_deploy_tag_is_selected_unchanged(make_seat, name):
    assert make_seat().ns["select_deploy_tag"](name) == name


def test_5248_a_single_release_tag_alone_is_refused_as_no_deploy_tag(make_seat):
    _refusal(make_seat(record={"alpha_tag": "v0.5.8"}), "no deploy tag")


def test_5248_t2_two_deploy_tags_are_refused_and_both_are_named(make_seat):
    for raw in (f"{SET_BASE},{SET_GREEN}", f"{SET_GREEN},v0.5.8,{SET_BASE}"):
        msg = _refusal(make_seat(record={"alpha_tag": raw}), "more than one deploy tag")
        assert repr(SET_BASE) in msg and repr(SET_GREEN) in msg, msg


def test_5248_t2_the_same_two_in_the_other_order_is_refused_too_ordering_never_decides(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": f"{SET_GREEN},{SET_BASE}"}), "more than one deploy tag")
    assert repr(SET_BASE) in msg and repr(SET_GREEN) in msg, msg


def test_5248_t3_a_set_with_no_deploy_tag_is_refused_and_the_record_is_named(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": "v0.5.8,v0.5.7"}), "no deploy tag")
    assert "'v0.5.8,v0.5.7'" in msg, msg


def test_5248_a_deploy_shaped_part_that_is_not_the_gates_pattern_counts_as_no_deploy_tag(make_seat):
    _refusal(make_seat(record={"alpha_tag": "deploy/garbage,v0.5.8"}), "no deploy tag")


def test_5248_t4_a_part_that_is_not_deployable_is_refused_and_quoted(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": f"{SET_GREEN},junk"}), "not a deployable tag")
    assert "'junk'" in msg, msg
    _refusal(make_seat(record={"alpha_tag": f"none,{SET_GREEN}"}), "not a deployable tag")


def test_5248_t6_a_long_junk_part_is_echoed_bounded(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": f"{SET_GREEN},{'j' * 500}"}), "not a deployable tag")
    assert "j" * 64 in msg and "j" * 65 not in msg, msg


def test_5248_t6_the_zero_deploy_tag_refusal_bounds_the_record_it_echoes(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(["v0.5.8"] * 200)}), "no deploy tag")
    assert len(msg) < 400, len(msg)


@pytest.mark.parametrize("raw", [",", " , ,", ",,,"])
def test_5248_a_record_of_only_empty_parts_is_the_missing_tag_refusal(make_seat, raw):
    _refusal(make_seat(record={"alpha_tag": raw}), "alpha_tag is missing")


def test_5248_the_none_and_empty_refusals_are_as_before(make_seat):
    _refusal(make_seat(record={"alpha_tag": "none"}), "alpha_tag is none")
    _refusal(make_seat(record={"alpha_tag": None}), "alpha_tag is missing")


@pytest.mark.parametrize("tail", ["v0.5.8,v0.5.8-rc3", "v0.5.8", None])
def test_5248_t7_a_gate_run_with_the_set_passes_with_no_hand_edit_and_verifies_the_selected_tag(make_seat, tail):
    raw = SET_GREEN if tail is None else f"{SET_GREEN},{tail}"
    seat = make_seat(tag=SET_GREEN, record={"alpha_tag": raw})
    got = dict(l.split("=", 1) for l in seat.gate().splitlines())
    assert got["ref"] == _git(seat.repo, "rev-parse", f"refs/tags/{SET_GREEN}")  # the selected tag's object
    assert got["state"] == "green"


def test_5248_t7_the_set_still_runs_the_tag_checks_a_deploy_tag_the_clone_lacks_is_refused(make_seat):
    seat = make_seat(tag=SET_GREEN, record={"alpha_tag": "deploy/2026-12-15-green,v0.5.8"})
    with pytest.raises(seat.ns["Refused"]) as info:
        seat.gate()
    assert "tag name must match" not in str(info.value), str(info.value)  # it got past the name, to the tag lookup


# ---- #5248 fold of fairy round 1: anchoring, duplicates, fullmatch, and the total bound of the multi-tag message


@pytest.mark.parametrize("part", ["xv1", "release-v1", "my-deploy/x", "deploy-x"])
def test_5248_r1_a_part_that_only_contains_v_or_deploy_slash_is_not_deployable(make_seat, part):
    """Rule 2 is anchored at the start: `search` would let these through; `(v|deploy)` without the slash would let
    `deploy-x` through."""
    msg = _refusal(make_seat(record={"alpha_tag": f"{SET_GREEN},{part}"}), "not a deployable tag")
    assert repr(part) in msg, msg


@pytest.mark.parametrize("raw", [f"{SET_GREEN},{SET_GREEN}", f"{SET_GREEN},v0.5.8,{SET_GREEN}"])
def test_5248_r1_the_same_deploy_tag_listed_twice_is_refused_as_more_than_one(make_seat, raw):
    """INFERRED from the ruling's "two or more": the installer writes a sorted set, so a repeat is not an installer
    shape; it is refused, not de-duplicated."""
    msg = _refusal(make_seat(record={"alpha_tag": raw}), "more than one deploy tag")
    assert repr(SET_GREEN) in msg, msg


@pytest.mark.parametrize("bad", [f"{SET_GREEN}X", f"{SET_GREEN}-", "deploy/2026-12-14-greenX", "deploy/2026-12-14-green-"])
def test_5248_r1_a_deploy_shaped_part_that_is_only_a_prefix_match_is_no_deploy_tag(make_seat, bad):
    """`found` takes full matches only: a part that merely starts like a deploy tag is zero deploy tags (this
    gate's message), not a pass to verify_tag's name-shape refusal."""
    msg = _refusal(make_seat(record={"alpha_tag": f"{bad},v0.5.8"}), "no deploy tag")
    assert "tag name must match" not in msg, msg


def _days(n):
    return [f"deploy/2026-12-{d:02d}" for d in range(1, n + 1)]


def test_5248_r1_three_candidates_are_all_named(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(_days(3))}), "more than one deploy tag")
    assert all(repr(t) in msg for t in _days(3)) and "more" not in msg.split("tag:", 1)[1], msg


def test_5248_r1_five_candidates_are_all_named_and_there_is_no_and_more(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(_days(5))}), "more than one deploy tag")
    assert all(repr(t) in msg for t in _days(5)) and " and " not in msg, msg


def test_5248_r1_eight_candidates_name_five_and_say_and_three_more(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(_days(8))}), "more than one deploy tag")
    assert all(repr(t) in msg for t in _days(5)) and not any(repr(t) in msg for t in _days(8)[5:]), msg
    assert msg.endswith(" and 3 more"), msg


def test_5248_r1_six_candidates_say_and_one_more(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(_days(6))}), "more than one deploy tag")
    assert msg.endswith(" and 1 more") and repr(_days(6)[5]) not in msg, msg


def test_5248_r1_a_hundred_thousand_repeated_parts_are_refused_with_a_small_message(make_seat):
    msg = _refusal(make_seat(record={"alpha_tag": ",".join([SET_GREEN] * 100000)}), "more than one deploy tag")
    assert len(msg) < 1024, len(msg)
    assert msg.endswith(" and 99995 more"), msg[-40:]


# ---- #5256: a same-date pair {deploy/D, deploy/D-green} on one commit is one deployable state; the gate verifies green

PD = "2026-12-20"
PAIR_BASE = f"deploy/{PD}"
PAIR_GREEN = f"deploy/{PD}-green"


def _pair_seat(make_seat, shims, record, *, base=True, green=True):
    """A seat whose clone holds the tags asked for on one commit, each correctly signed over the installed tree, so
    that EITHER name would verify on this seat: the gate's `ref` then says which one it chose."""
    seat = make_seat(tag=PAIR_GREEN if green else PAIR_BASE, record={"alpha_tag": record})
    if green and base:
        sign_tag(seat.repo, shims, PAIR_BASE, message=annotation(seat.repo, tester="sol", digest=seat.digest, tier="dev"))
    return seat


def _ref_of(seat, name):
    return _git(seat.repo, "rev-parse", f"refs/tags/{name}")


@pytest.mark.parametrize("order", [f"{PAIR_BASE},{PAIR_GREEN}", f"{PAIR_GREEN},{PAIR_BASE}"])
def test_5256_a_same_date_pair_passes_and_the_gate_verified_the_green_tag(make_seat, shims, order):
    seat = _pair_seat(make_seat, shims, order)
    assert _ref_of(seat, PAIR_BASE) != _ref_of(seat, PAIR_GREEN)
    got = dict(l.split("=", 1) for l in seat.gate().splitlines())
    assert got["ref"] == _ref_of(seat, PAIR_GREEN), "the green tag object, not the base"
    assert got["state"] == "green" and "tester" not in got


@pytest.mark.parametrize(
    "raw",
    [
        f"{PAIR_BASE},{PAIR_GREEN},v0.5.8,v0.5.8-rc3",
        f"{PAIR_GREEN},v0.5.8,{PAIR_BASE},v0.5.8-rc3",
        f"v0.5.8,{PAIR_GREEN},v0.5.8-rc3,{PAIR_BASE}",
        f"{PAIR_BASE}, {PAIR_GREEN}, v0.5.8",
        f"{PAIR_GREEN} , {PAIR_BASE} ,, v0.5.8",
    ],
)
def test_5256_the_real_record_shape_pair_beside_release_tags_selects_green(make_seat, shims, raw):
    seat = _pair_seat(make_seat, shims, raw)
    got = dict(l.split("=", 1) for l in seat.gate().splitlines())
    assert got["ref"] == _ref_of(seat, PAIR_GREEN) and got["state"] == "green"


@pytest.mark.parametrize("raw", [f"{PAIR_BASE},{PAIR_GREEN}", f"{PAIR_GREEN},v0.5.8,{PAIR_BASE}", f"v1,{PAIR_BASE}, {PAIR_GREEN}"])
def test_5256_select_deploy_tag_returns_the_green_name_of_a_pair(make_seat, raw):
    assert make_seat().ns["select_deploy_tag"](raw) == PAIR_GREEN


@pytest.mark.parametrize(
    "a,b",
    [
        (PAIR_BASE, "deploy/2026-12-21-green"),  # same month, other day: the whole date must match
        ("deploy/2026-12-20", "deploy/2027-12-20-green"),  # other year
        ("deploy/2026-11-20", "deploy/2026-12-20-green"),  # other month
        ("deploy/2026-12-21", PAIR_GREEN),
    ],
)
def test_5256_a_pair_of_different_dates_is_refused_in_both_orders_naming_both(make_seat, a, b):
    for raw in (f"{a},{b}", f"{b},{a}"):
        msg = _refusal(make_seat(record={"alpha_tag": raw}), "more than one deploy tag")
        assert repr(a) in msg and repr(b) in msg, msg


@pytest.mark.parametrize(
    "a,b",
    [
        (PAIR_GREEN, "deploy/2026-12-21-green"),  # two greens
        (PAIR_GREEN, PAIR_GREEN),  # the same green twice
        (PAIR_BASE, "deploy/2026-12-21"),  # two bases of different dates
        (PAIR_BASE, PAIR_BASE),  # the same base twice
    ],
)
def test_5256_two_greens_or_two_bases_are_refused_in_both_orders(make_seat, a, b):
    for raw in (f"{a},{b}", f"{b},{a},v0.5.8"):
        msg = _refusal(make_seat(record={"alpha_tag": raw}), "more than one deploy tag")
        assert repr(a) in msg and repr(b) in msg, msg


@pytest.mark.parametrize("extra", ["deploy/2026-12-21", "deploy/2026-12-21-green", PAIR_BASE, PAIR_GREEN])
def test_5256_three_deploy_names_are_refused_even_when_two_of_them_are_a_pair(make_seat, extra):
    msg = _refusal(make_seat(record={"alpha_tag": f"{PAIR_BASE},{extra},{PAIR_GREEN}"}), "more than one deploy tag")
    assert repr(PAIR_BASE) in msg and repr(PAIR_GREEN) in msg and repr(extra) in msg, msg


def test_5256_a_refused_pair_message_is_bounded_like_the_rest(make_seat):
    days = [f"deploy/2026-12-{d:02d}" for d in range(1, 9)]
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(days + [PAIR_BASE, PAIR_GREEN])}), "more than one deploy tag")
    assert msg.endswith(" and 5 more") and len(msg) < 400, msg


def test_5256_a_pair_whose_green_is_not_in_the_clone_is_refused_for_the_green_name_not_a_base_fallback(make_seat, shims):
    seat = _pair_seat(make_seat, shims, f"{PAIR_BASE},{PAIR_GREEN},v0.5.8", green=False)  # only the base is in the clone, and verifies
    msg = _refusal(seat, f"tag {PAIR_GREEN} not found in the repository")
    assert PAIR_BASE not in msg.replace(PAIR_GREEN, ""), msg


@pytest.mark.parametrize("junk", ["-greenX", "-green-", "X", "-Green"])
def test_5256_a_pair_with_trailing_junk_never_counts_as_a_pair_and_green_is_not_chosen_by_prefix(make_seat, shims, junk):
    """`D,D-greenX` has ONE deploy name (D); the junk part is deploy-shaped, so rule 2 lets it by, and it is not a
    second name. Green is never chosen for it: the gate asks for D, and a clone holding only the green is refused."""
    seat = _pair_seat(make_seat, shims, f"{PAIR_BASE},{PAIR_GREEN}{junk},v0.5.8", base=False)
    _refusal(seat, f"tag {PAIR_BASE} not found in the repository")


# ---- #5213 cell 17, as narrowed by #5618: a record with no deploy name is refused unless it names ONE -rcN tag
#
# A record holding exactly one `vX.Y.Z-rcN` now reaches the soak state (the #5618 cells below); the signature
# on that tag is still required. Two or more candidates, or a release tag alone, stay refused.


@pytest.mark.parametrize(
    "alpha_tag, reason",
    [("v0.5.9-rc1,v0.5.9-rc2", "more than one release candidate tag"), ("v0.5.9", "the deploy record lists no deploy tag")],
)
def test_run_gate_5213_a_record_holding_only_rc_or_release_tags_is_refused(make_seat, alpha_tag, reason):
    seat = make_seat(record={"alpha_tag": alpha_tag})
    msg = _refusal(seat, reason)
    if reason.startswith("the deploy record lists no"):
        assert "deploy/YYYY-MM-DD" in msg


def test_run_gate_5213_an_rc_tag_beside_a_signed_deploy_tag_is_still_the_deploy_tag_that_is_verified(make_seat):
    """The refusal above is about the absence of a deploy name; an rc listed beside one changes nothing."""
    seat = make_seat(record={"alpha_tag": f"v0.5.9-rc1,{BASE_TAG}"})
    assert seat.gate().startswith("ref=")


# ------------------------------------------------------------------ #5618: a signed `vX.Y.Z-rcN` tag is the soak state
#
# Any seat may take it; no tester line is needed and one that is present is never printed. Every other tag check
# applies. The gate selects it only from a deploy record that has no `deploy/*` name and exactly one rc name.

RC_TAG = "v0.5.9-rc1"


def _sign_rc(repo, shims, name=RC_TAG, **kw):
    sign_tag(repo, shims, name, message=annotation(repo, **{"tester": None, **kw}))


def _sign_rc_with_line(repo, shims, key: str, line: str) -> None:
    """A signed rc tag whose `key:` line is replaced by `line` (`annotation(drop=...)` would drop an `extra` line too)."""
    message, n = re.subn(rf"(?m)^{key}:.*$", lambda _: line, annotation(repo, tester=None))
    assert n == 1, key
    sign_tag(repo, shims, RC_TAG, message=message)


@pytest.mark.parametrize("name", [RC_TAG, "v10.20.30-rc12"])
def test_5618_a_signed_rc_tag_is_accepted_as_the_soak_state(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims, name)
    r = _verify(repo, shims, name)
    assert r.returncode == 0, r.stderr
    got = tag_line(r)
    assert set(got) == EXPECTED_GREEN_KEYS
    assert got["state"] == "soak" and got["signer"] == "holder-a"
    assert got["tag"] == _git(repo, "rev-parse", f"refs/tags/{name}")
    assert got["commit"] == _git(repo, "rev-parse", "HEAD") and got["annotation_digest"] == DIGEST


@pytest.mark.parametrize("config", [None, {"agent_name": "another-seat"}, {"agent_name": ""}])
def test_5618_soak_needs_no_seat_identity(tmp_path, shims, config):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims)
    r = _verify(repo, shims, RC_TAG, home=_seat(tmp_path, config))
    assert r.returncode == 0, r.stderr
    assert tag_line(r)["state"] == "soak"
    none = _verify(repo, shims, RC_TAG, home=None)
    assert none.returncode == 0 and tag_line(none)["state"] == "soak", none.stderr


@pytest.mark.parametrize("tester", ["zed", "holder-a"])
def test_5618_a_tester_line_on_a_soak_tag_is_ignored_and_never_printed(tmp_path, shims, tester):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims, tester=tester)  # `holder-a` is the signer: the own-seat rule is the tagged state's only
    r = _verify(repo, shims, RC_TAG)
    assert r.returncode == 0, r.stderr
    assert "tester" not in tag_line(r) and tester not in r.stdout.replace("signer=holder-a", "")


@pytest.mark.parametrize("own", ["v0.5.9-rc2", "v0.5.9", GREEN_TAG])
def test_5618_soak_refuses_a_signed_object_whose_inner_name_is_another(tmp_path, shims, own):
    """A replay: an old or other-state signed object under an rc ref name."""
    repo = make_repo(tmp_path / "r")
    sign_tag(repo, shims, own, message=annotation(repo, tester=None))
    old = _git(repo, "rev-parse", f"refs/tags/{own}")
    _git(repo, "update-ref", f"refs/tags/{RC_TAG}", old)
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert f"named {own}, not {RC_TAG}" in r.stderr


def test_5618_a_soak_object_is_not_accepted_under_a_deploy_name(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims)
    old = _git(repo, "rev-parse", f"refs/tags/{RC_TAG}")
    for name in (BASE_TAG, GREEN_TAG):
        _git(repo, "update-ref", f"refs/tags/{name}", old)
        r = _verify(repo, shims, name)
        _refused(r)
        assert f"named {RC_TAG}, not {name}" in r.stderr


def test_5618_a_lightweight_or_unsigned_rc_tag_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _git(repo, "tag", RC_TAG)
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert "not an annotated tag" in r.stderr
    _git(repo, "tag", "-f", "-a", "-m", annotation(repo, tester=None), RC_TAG)
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert "not a good signature by a pinned key" in r.stderr
    _git(repo, "tag", "-d", RC_TAG)
    _sign_rc(repo, shims)
    r = _verify(repo, shims, RC_TAG, env={"FAKE_VERIFY": "bad"})
    _refused(r)
    assert "signature did not verify" in r.stderr


def test_5618_a_soak_tag_signed_by_a_key_that_is_not_pinned_refuses(tmp_path, shims):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims)
    r = run("verify-tag", repo, RC_TAG, PIN_B, shims=shims)
    _refused(r)
    assert "pinned key" in r.stderr


@pytest.mark.parametrize("key", ["commit", "tree", "digest", "tier"])
def test_5618_soak_refuses_a_missing_key_line(tmp_path, shims, key):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims, drop=(key,))
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert f"missing {key}" in r.stderr


@pytest.mark.parametrize(
    "key, line",
    [("commit", "commit: " + "a" * 39), ("tree", "tree:" + "a" * 40), ("digest", "digest: " + "c" * 63), ("tier", "tier: Dev")],
)
def test_5618_soak_refuses_a_malformed_key_line(tmp_path, shims, key, line):
    repo = make_repo(tmp_path / "r")
    _sign_rc_with_line(repo, shims, key, line)
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert f"malformed {key}" in r.stderr


@pytest.mark.parametrize("key", ["commit", "tree"])
def test_5618_soak_refuses_a_commit_or_tree_that_is_not_the_tags(tmp_path, shims, key):
    repo = make_repo(tmp_path / "r")
    _sign_rc_with_line(repo, shims, key, f"{key}: {'e' * 40}")
    r = _verify(repo, shims, RC_TAG)
    _refused(r)
    assert f"{key} is not the {key} the tag points at" in r.stderr


@pytest.mark.parametrize(
    "name",
    [
        "v0.5.9",  # the final release name is not a soak name
        "v0.5.9-rc",
        "v0.5.9-rc1x",
        "v0.5.9-rc1-green",
        "v0.5.9-RC1",
        "v0.5-rc1",
        "v0x5.9-rc1",  # each dot is a literal dot, the first
        "v0.5x9-rc1",  # and the second
        "0.5.9-rc1",
        "vv0.5.9-rc1",
        "v0.5.9-rc1\n",
        "v0.5.9-rc1 ",
        "v0.5.9-rc\u0661",  # a non-ASCII digit
        "refs/tags/v0.5.9-rc1",
    ],
)
def test_5618_only_the_exact_rc_name_shape_is_a_soak_name(tmp_path, shims, name):
    repo = make_repo(tmp_path / "r")
    _sign_rc(repo, shims, "v0.5.9")  # the final name is signed and in the clone: it is refused by NAME
    _sign_rc(repo, shims)
    r = _verify(repo, shims, name)
    _refused(r)
    assert "tag name must match" in r.stderr


# ---- selection from the deploy record


@pytest.mark.parametrize(
    "raw",
    [RC_TAG, f"{RC_TAG},v0.5.9", f"v0.5.8,{RC_TAG}", f" {RC_TAG} ,, v0.5.9 ,", f"{RC_TAG},v0.5.9-rc", f"{RC_TAG},v0.5.9-rc2-hotfix"],
)
def test_5618_select_takes_the_one_rc_name_when_there_is_no_deploy_name(make_seat, raw):
    assert make_seat().ns["select_deploy_tag"](raw) == RC_TAG


@pytest.mark.parametrize(
    "raw, chosen",
    [
        ("deploy/2027-01-01,v0.5.9-rc1", "deploy/2027-01-01"),  # today's record
        ("v0.5.9-rc1,deploy/2027-01-01", "deploy/2027-01-01"),
        ("v0.5.9-rc1,v0.5.9-rc2,deploy/2027-01-01", "deploy/2027-01-01"),
        ("deploy/2027-01-01,v0.5.9-rc1,deploy/2027-01-01-green", "deploy/2027-01-01-green"),
    ],
)
def test_5618_a_deploy_name_is_selected_as_before_whatever_rc_names_sit_beside_it(make_seat, raw, chosen):
    assert make_seat().ns["select_deploy_tag"](raw) == chosen


@pytest.mark.parametrize(
    "raw, reason",
    [
        ("deploy/garbage,v0.5.9-rc1", "no deploy tag"),  # ANY deploy/ part: the rc is not a fallback
        ("deploy/2027-01-01x,v0.5.9-rc1", "no deploy tag"),
        ("deploy/2027-01-01,deploy/2027-01-02,v0.5.9-rc1", "more than one deploy tag"),
    ],
)
def test_5618_a_deploy_refusal_is_not_rescued_by_an_rc_name(make_seat, raw, reason):
    _refusal(make_seat(record={"alpha_tag": raw}), reason)


@pytest.mark.parametrize(
    "raw",
    ["v0.5.9-rc1,v0.5.9-rc2", "v0.5.9-rc2,v0.5.8,v0.5.9-rc1", "v0.5.9-rc1,v0.5.9-rc1"],
)
def test_5618_two_rc_names_refuse_and_both_are_named(make_seat, raw):
    msg = _refusal(make_seat(record={"alpha_tag": raw}), "more than one release candidate tag")
    for name in [p for p in raw.split(",") if "-rc" in p]:
        assert repr(name) in msg, msg


def test_5618_the_two_rc_refusal_is_bounded_like_the_rest(make_seat):
    names = [f"v0.5.9-rc{n}" for n in range(1, 9)]
    msg = _refusal(make_seat(record={"alpha_tag": ",".join(names)}), "more than one release candidate tag")
    assert msg.endswith(" and 3 more") and len(msg) < 400, msg
    huge = _refusal(make_seat(record={"alpha_tag": ",".join([f"v0.5.9-rc{'1' * 500}"] * 1000)}), "more than one release candidate tag")
    assert len(huge) < 600, len(huge)


# ---- the gate end to end


@pytest.mark.parametrize("record", [RC_TAG, f"{RC_TAG},v0.5.9"])
@pytest.mark.parametrize("agent", ["seat-one", "seat-two"])
def test_5618_a_candidate_install_record_passes_the_gate_as_soak(make_seat, record, agent):
    seat = make_seat(tag=RC_TAG, tester=None, record={"alpha_tag": record}, config={"agent_name": agent})
    got = dict(l.split("=", 1) for l in seat.gate().splitlines())
    assert list(got) == ["ref", "digest", "annotation_digest", "state", "signer"]
    assert got["state"] == "soak" and got["ref"] == _ref_of(seat, RC_TAG) and got["digest"] == seat.digest


def test_5618_the_cli_gate_prints_soak(make_seat, shims):
    seat = make_seat(tag=RC_TAG, tester=None)
    r = _cli(seat.helper, shims, "update", "--seat-home", str(seat.home), "--mod-root", str(seat.mod))
    assert r.returncode == 0, r.stderr
    assert "state=soak\n" in r.stdout and "tester=" not in r.stdout


def test_5618_a_candidate_record_whose_tag_the_clone_lacks_is_refused_for_that_name(make_seat):
    seat = make_seat(record={"alpha_tag": RC_TAG})  # the clone holds only the base deploy tag
    _refusal(seat, f"tag {RC_TAG} not found in the repository")


def test_5618_an_unsigned_candidate_tag_does_not_pass_the_gate(make_seat):
    seat = make_seat(record={"alpha_tag": RC_TAG})
    _git(seat.repo, "tag", "-a", "-m", "candidate", RC_TAG)
    _refusal(seat, "signature")  # the fake gpg is satisfied only by a signature block in the object


@pytest.mark.parametrize("tampered", ["commit", "tier", "tree"])
def test_5627_a_candidate_seat_gets_the_same_installed_checks_as_a_deploy_seat(make_seat, tampered):
    seat = make_seat(tag=RC_TAG, tester=None)
    assert "state=soak" in seat.gate().splitlines()  # control: untampered, this seat passes
    if tampered == "commit":
        flipped = ("0" if seat.sha[0] != "0" else "1") + seat.sha[1:12]
        (seat.home / ".deployed-version").write_text(f"alpha_tag={RC_TAG}\nalpha_sha={flipped}\nalpha_dirty=clean\n")
        match = "signed commit differs from the installed record"
    elif tampered == "tier":  # the manifest is in the digested tree too: the tier refusal comes first
        (seat.root / ".engram-build-manifest.json").write_text(json.dumps({"tier": "essential"}))
        match = "installed tier essential, signed tier dev"
    else:
        (seat.root / "mod" / "a.txt").write_text("tampered\n")
        match = "the installed tree differs from the signed digest"
    _refusal(seat, match)


def test_5618_the_readme_documents_the_soak_state():
    readme = (MOD / "README.md").read_text(encoding="utf-8")
    for word in ("vX.Y.Z-rcN", "soak (candidate)"):
        assert word in readme, word
