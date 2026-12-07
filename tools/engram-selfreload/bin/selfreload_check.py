#!/usr/bin/env python3
"""selfreload_check.py: the content-binding helper of the engram-selfreload mod (#4327).

The mod runs this by argument vector (never a shell string) before an `update` or
`reload` step. It binds what is about to be installed to a signed tag, and what is
installed to that tag's tree. It fails closed: anything missing, odd or unverifiable
is a refusal (non-zero exit, the reason on stderr, nothing that looks like a pass on
stdout).

These checks live in files the agent can edit. They prevent accidents and make each
upgrade visible in a record. The binding holds against an agent that can change data
and configuration, not against one that edits the plugin tree, which is the boot path
no mod gates.

Subcommands
-----------
digest <root> [--lines]
    The tree digest. Walk <root>; for every regular file print one line
    `<sha256 hex> <octal mode> <relative path>`. Paths are BYTES (os.fsencode),
    relative to <root>, '/'-separated, sorted bytewise. Lines are joined with LF and
    there is ONE trailing LF after the last line (so the empty tree digests the empty
    byte string). The digest is the sha256 of those joined bytes, in hex.
    Excluded: any `.git/`, `__pycache__/` or `.pytest_cache/` directory, and any
    `*.pyc` file. Refused (exit 1, reason on stderr, no digest printed): a missing or
    non-directory root, ANY symlink (even one inside an excluded name), a path with LF
    or CR in it, an unreadable file or directory, and any file that is not a regular
    file or directory (a named pipe, a device node). `--lines` prints the rows, then the
    digest as the last line, for debugging and for the tests.

verify-tag <repo> <tagname> <fingerprint>
    Print `tag=<tag object id>` and `tree=<tree id>`. Refused: an empty fingerprint;
    a name that is not `deploy/YYYY-MM-DD`; a tag that does not exist; a tag that is
    not an ANNOTATED tag object; a tag that does not peel to a commit; a signature
    that git/gpg does not verify as GOODSIG with a VALIDSIG whose key matches the
    fingerprint. The name is resolved ONCE to an object id; every later call names the
    id, never the name again. The repo's own gpg.program is not trusted: gpg is the
    `gpg` on PATH.

export-and-compare <repo> <tree-id> <installed-root>
    Export THAT tree id (by id, never by name) into a fresh temp dir, digest both
    sides with the same exclusions, print `exported=<digest>` and `installed=<digest>`,
    and exit 0 only when they are equal.

gate <step>
    What the mod runs. `step` is `update` or `reload`. Refuses everything while
    PINNED_FINGERPRINT is empty, which it is in PR-A of #4327: the shipped state is
    that update and reload are refused in every case. With a pinned fingerprint it
    still refuses until the gate's inputs are wired (a later PR).

No network. Standard library only.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

# The pinned release-key fingerprint. EMPTY in PR-A on purpose: `gate` refuses everything.
PINNED_FINGERPRINT = ""

TAG_NAME = re.compile(r"deploy/[0-9]{4}-[0-9]{2}-[0-9]{2}")
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
FINGERPRINT = re.compile(r"[0-9A-Fa-f]{40,64}")
EXCLUDED_DIRS = {b".git", b"__pycache__", b".pytest_cache"}


class Refused(Exception):
    """A fail-closed refusal; the message is the reason printed on stderr."""


# --------------------------------------------------------------------------- digest


def _walk(root_b: bytes, rel_b: bytes, rows: list[tuple[bytes, str, int]]) -> None:
    here = os.path.join(root_b, rel_b) if rel_b else root_b
    try:
        entries = sorted(os.scandir(here), key=lambda e: e.name)
    except OSError as err:
        raise Refused(f"cannot read directory {os.fsdecode(rel_b) or '.'}: {err.strerror}") from err
    for entry in entries:
        name = entry.name  # bytes, because `here` is bytes
        rel = rel_b + b"/" + name if rel_b else name
        shown = os.fsdecode(rel)
        try:
            st = os.lstat(entry.path)
        except OSError as err:
            raise Refused(f"cannot stat {shown!r}: {err.strerror}") from err
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"symlink refused: {shown!r}")
        is_dir = stat.S_ISDIR(st.st_mode)
        if is_dir and name in EXCLUDED_DIRS:
            continue
        if not is_dir and name.endswith(b".pyc"):
            continue
        if b"\n" in name or b"\r" in name:
            raise Refused(f"a path with LF or CR in it is refused: {shown!r}")
        if is_dir:
            _walk(root_b, rel, rows)
        elif stat.S_ISREG(st.st_mode):
            try:
                h = hashlib.sha256()
                with open(entry.path, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 20), b""):
                        h.update(block)
            except OSError as err:
                raise Refused(f"unreadable file {shown!r}: {err.strerror}") from err
            rows.append((rel, h.hexdigest(), stat.S_IMODE(st.st_mode)))
        else:
            raise Refused(f"not a regular file or directory: {shown!r}")


def tree_rows(root: str | bytes) -> list[bytes]:
    root_b = os.fsencode(root)
    try:
        st = os.lstat(root_b)
    except OSError as err:
        raise Refused(f"root is missing or unreadable: {err.strerror}") from err
    if stat.S_ISLNK(st.st_mode):
        raise Refused("symlink refused: the root itself")
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("root is not a directory")
    rows: list[tuple[bytes, str, int]] = []
    _walk(root_b, b"", rows)
    rows.sort(key=lambda r: r[0])
    return [f"{sha} {mode:o} ".encode() + rel for rel, sha, mode in rows]


def rows_digest(lines: list[bytes]) -> str:
    """sha256 of the rows joined with LF, with ONE trailing LF after the last row."""
    return hashlib.sha256(b"".join(line + b"\n" for line in lines)).hexdigest()


def tree_digest(root: str | bytes) -> str:
    return rows_digest(tree_rows(root))


# --------------------------------------------------------------------------- git


def _git(repo: str, *args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"})
    try:
        return subprocess.run(
            ["git", "-C", repo, "-c", "gpg.program=gpg", "-c", "gpg.format=openpgp", *args],
            input=input_bytes,
            capture_output=True,
            env=env,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise Refused(f"git could not run: {err}") from err


def _git_text(repo: str, *args: str) -> str:
    r = _git(repo, *args)
    if r.returncode != 0:
        raise Refused(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout.decode("utf-8", "replace").strip()


def _need_repo(repo: str) -> None:
    if not os.path.isdir(repo):
        raise Refused("repo is missing or not a directory")


def verify_tag(repo: str, name: str, fingerprint: str) -> tuple[str, str]:
    if not fingerprint.strip():
        raise Refused("empty fingerprint: nothing to verify a signature against")
    if not FINGERPRINT.fullmatch(fingerprint):
        raise Refused("fingerprint is not a hex key fingerprint")
    if not TAG_NAME.fullmatch(name):
        raise Refused("tag name must match deploy/YYYY-MM-DD")
    _need_repo(repo)
    # Resolve the name ONCE. From here on only the object id is named.
    tag_id = _git_text(repo, "rev-parse", "--verify", "-q", f"refs/tags/{name}")
    if not OBJECT_ID.fullmatch(tag_id):
        raise Refused("tag did not resolve to an object id")
    if _git_text(repo, "cat-file", "-t", tag_id) != "tag":
        raise Refused("tag is not an annotated tag object (a lightweight tag is refused)")
    if _git_text(repo, "cat-file", "-t", f"{tag_id}^{{}}") != "commit":
        raise Refused("tag does not peel to a commit")
    v = _git(repo, "verify-tag", "--raw", tag_id)
    status = (v.stdout + b"\n" + v.stderr).decode("utf-8", "replace")
    good = valid = False
    want = fingerprint.upper()
    for line in status.splitlines():
        if not line.startswith("[GNUPG:] "):
            continue
        parts = line[len("[GNUPG:] ") :].split()
        if not parts:
            continue
        if parts[0] in ("BADSIG", "ERRSIG", "EXPSIG", "EXPKEYSIG", "REVKEYSIG"):
            raise Refused(f"signature did not verify ({parts[0]})")
        if parts[0] == "GOODSIG":
            good = True
        if parts[0] == "VALIDSIG" and len(parts) >= 2:
            signer = parts[10] if len(parts) >= 11 else parts[1]
            if signer.upper() == want:
                valid = True
    if v.returncode != 0 or not (good and valid):
        raise Refused("signature is not a good signature by the pinned fingerprint")
    tree_id = _git_text(repo, "rev-parse", "--verify", f"{tag_id}^{{tree}}")
    if not OBJECT_ID.fullmatch(tree_id):
        raise Refused("tag did not peel to a tree id")
    return tag_id, tree_id


def export_tree(repo: str, tree_id: str, dest: str) -> None:
    """Export the tree object `tree_id` into `dest` (a fresh directory). By id only."""
    if not OBJECT_ID.fullmatch(tree_id):
        raise Refused("tree id must be a full hex object id")
    _need_repo(repo)
    if _git_text(repo, "cat-file", "-t", tree_id) != "tree":
        raise Refused("that id is not a tree")
    r = _git(repo, "-c", "tar.umask=0022", "archive", "--format=tar", tree_id)
    if r.returncode != 0:
        raise Refused(f"git archive failed: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    root = os.path.realpath(dest)
    try:
        with tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:") as tar:
            for member in tar:
                if member.name in ("pax_global_header",) or member.type in (tarfile.XGLTYPE, tarfile.XHDTYPE):
                    continue
                parts = member.name.split("/")
                if member.name.startswith("/") or ".." in parts:
                    raise Refused(f"unsafe path in export: {member.name!r}")
                if member.issym() or member.islnk():
                    raise Refused(f"symlink in the tree refused: {member.name!r}")
                target = os.path.join(root, *[p for p in parts if p])
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                elif member.isreg():
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    data = tar.extractfile(member)
                    assert data is not None
                    with open(target, "wb") as fh:
                        fh.write(data.read())
                    os.chmod(target, member.mode & 0o7777)
                else:
                    raise Refused(f"not a regular file or directory in the tree: {member.name!r}")
    except (tarfile.TarError, OSError) as err:
        raise Refused(f"export failed: {err}") from err


def export_and_compare(repo: str, tree_id: str, installed: str) -> tuple[str, str]:
    installed_digest = tree_digest(installed)
    tmp = tempfile.mkdtemp(prefix="selfreload-export-")
    try:
        export_tree(repo, tree_id, tmp)
        exported_digest = tree_digest(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return exported_digest, installed_digest


# --------------------------------------------------------------------------- CLI


def _usage() -> Refused:
    return Refused(
        "usage: selfreload_check.py digest <root> [--lines] | verify-tag <repo> <tag> <fingerprint> | "
        "export-and-compare <repo> <tree-id> <installed-root> | gate <update|reload>"
    )


def main(argv: list[str]) -> int:
    try:
        if not argv:
            raise _usage()
        cmd, args = argv[0], argv[1:]
        if cmd == "digest":
            if len(args) == 1:
                print(tree_digest(args[0]))
            elif len(args) == 2 and args[1] == "--lines":
                rows = tree_rows(args[0])
                out = [r.decode("utf-8", "surrogateescape") for r in rows]
                digest = rows_digest(rows)
                sys.stdout.write("".join(line + "\n" for line in out) + digest + "\n")
            else:
                raise _usage()
        elif cmd == "verify-tag":
            if len(args) != 3:
                raise _usage()
            tag_id, tree_id = verify_tag(args[0], args[1], args[2])
            print(f"tag={tag_id}")
            print(f"tree={tree_id}")
        elif cmd == "export-and-compare":
            if len(args) != 3:
                raise _usage()
            exported, installed = export_and_compare(args[0], args[1], args[2])
            print(f"exported={exported}")
            print(f"installed={installed}")
            if exported != installed:
                raise Refused("the installed tree differs from the tagged tree")
        elif cmd == "gate":
            if len(args) != 1 or args[0] not in ("update", "reload"):
                raise _usage()
            if not PINNED_FINGERPRINT:
                raise Refused("no pinned key fingerprint is set: update and reload are refused")
            raise Refused("the gate's inputs are not wired in this build: refused")
        else:
            raise _usage()
    except Refused as why:
        sys.stderr.write(f"selfreload_check: refused: {why}\n")
        return 1
    except Exception as err:  # fail closed on anything unforeseen
        sys.stderr.write(f"selfreload_check: refused: unexpected {type(err).__name__}: {err}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
