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
    Excluded: any directory named `types` whose parent is named `.claude-plugin` (the engine writes it when
    it loads a mod; it follows the Claude Code version, not the release; nothing else under `.claude-plugin/`
    is excluded). Also any `.git/`, `__pycache__/` or `.pytest_cache/` directory (so a `.pyc`
    inside `__pycache__/` is out). A `.pyc` anywhere else is COUNTED: Python can import
    a sourceless `.pyc`, so a stray one is code. (An unchecked-hash `.pyc` inside
    `__pycache__/` is therefore outside the binding; the README says so.) Refused (exit 1, reason on stderr, no digest printed): a missing or
    non-directory root, ANY symlink (even one inside an excluded name), a path with LF
    or CR in it, an unreadable file or directory, and any file that is not a regular
    file or directory (a named pipe, a device node). `--lines` prints the rows, then the
    digest as the last line, for debugging and for the tests.

verify-tag <repo> <tagname> <fingerprint>=<holder>[,<fingerprint>=<holder>...] [--seat-home <dir>]
    Three states, ONE path. `deploy/YYYY-MM-DD` is the TAGGED state (only the seat the
    annotation names as the tester may take it); `deploy/YYYY-MM-DD-green` is the GREEN
    state (any seat); `vX.Y.Z-rcN`, a signed release candidate, is the SOAK state (any
    seat, no tester line; one that is present is ignored). All three names go through the
    identical checks below, the tester rules aside; there is no second, weaker path. Exit 0 prints `tag=<tag object id>`, `tree=<tree id>`,
    `commit=<commit id>`, `state=tagged|green|soak`, `tester=<name>` (tagged only),
    `annotation_digest=<64 hex>` and `signer=<holder>`. The pin is the argument: a comma-separated list of
    `<fingerprint>=<holder>` entries, the same shape as PINNED_KEYS (example:
    `AAAA...40hex=holder-a,BBBB...40hex=holder-b`). EITHER key verifies; `signer` is the holder whose key did,
    taken from the pin and never from the annotation. Refused: an empty pin; a malformed fingerprint (not 40 or
    64 hex), a malformed holder (not a seat name) or the same fingerprint twice (case-normalized), each before any
    tag work; any other tag name; a tag
    that does not exist; a tag that is not an ANNOTATED tag object; a tag that does not
    peel to a commit; a signature that git/gpg does not verify as GOODSIG with a VALIDSIG
    whose primary key is one of the pinned keys; an annotation that does not parse (below); and a
    tagged-state tag whose `tester` is the seat of the key that signed it (a holder never signs a release its
    own seat tests; checked after the signature and annotation, before the seat identity) and a tagged-state tag
    on a seat that is not the named tester (reason: "tagged, not green").
    The name is resolved ONCE to an object id; every later call names the id, never the
    name again. The repo's own gpg.program is not trusted: gpg is the `gpg` on PATH.

    The annotation is parsed ONLY AFTER the signature verifies, and only the signed part
    of the message (nothing from the signature block on). Key lines, exactly
    `key: value`, one per line: `tester: <seat name>` (tagged tags), `commit: <40 hex>`,
    `tree: <40 or 64 hex>`, `digest: <64 hex>`, `tier: essential|convenience|dev` (required in every
    state; `Release` carries it). A duplicate key refuses; a line that begins with
    a known key and is not exactly `key: value` with a valid value refuses; a required key
    that is missing refuses; `commit` and `tree` must be the ones the tag points at. An
    UNKNOWN key is ignored (never trusted, never printed): the green annotation also names
    the second approval, and a later key must not break an older checker.

    The seat's own name is config.json `agent_name` in the seat's ENGRAM home, the one place
    this repo records it. The home is the ARGUMENT `--seat-home <absolute dir>` (the mod passes
    the home it already resolved); this file reads no ENGRAM_HOME variable itself. No argument, a
    relative path, an unreadable file, an empty value or a non-string: the seat is NOT the
    tester. The match is exact, case-sensitive, never a substring. Green and soak need no identity.

diff <rootA> <rootB>
    The same comparison between two directories (tree_rows on each). Prints one line per path that is
    missing on a side or whose `<sha256> <mode>` differs (`<path>: a=<sha256> <mode> b=absent`), sorted
    bytewise, unbounded; paths and hashes only, never content. Exit 0 and no output when equal, exit 1
    and a reason on stderr when different. Refuses on the inputs `digest` refuses.

export-and-compare <repo> <tree-id> <installed-root>
    When the digests differ the refusal names the differing paths the same way (`tag=` is the exported
    tree, `installed=` the installed one), at most 20, then `and N more`. Export THAT tree id (by id, never by name) into a fresh temp dir, digest both
    sides with the same exclusions, print `exported=<digest>` and `installed=<digest>`,
    and exit 0 only when they are equal.

gate <update|reload> --seat-home <absolute dir> --mod-root <absolute dir>
    What the mod runs, from the installed plugin tree. `main()` calls `run_gate(step, seat_home, PINNED_KEYS, mod_root)`; there is NO
    command-line way to pass another key (any extra argument is a usage refusal). Exit 0
    prints `format_gate_success` (the lines `ref`, `digest`, `annotation_digest`, `state`, `tester` (tagged only), `signer`); any refusal is a reason on stderr. The first
    failure refuses, in this order:
      1. an empty pin (`no pinned release key is set: update and reload are refused`; a tree
         edited back to `{}`, and it stays FIRST), then a malformed or duplicate pin entry;
      2. `seat_home` is absolute and exists (no `--seat-home` refuses here, with a usage reason);
      2b. `--mod-root` is given, absolute, and resolves to `<seat_home>/marketplace/plugins/engram/tools/engram-selfreload`
         (the mod folder inside the installed tree), and this helper file itself resolves to `bin/selfreload_check.py`
         inside it. Both refusals name both paths. They come after the seat-home checks and before the deploy
         record; `digest`, `diff` and `export-and-compare` never look at the position;
      3. `<seat_home>/.deployed-version` (`key=value` lines) is readable, with `alpha_tag` set and
         not `none` (it may be the comma-joined set of deployable tags: `select_deploy_tag` picks the one
         deploy tag name in it, or, in a record with no `deploy/` part, the one `vX.Y.Z-rcN` name), `alpha_sha` 7 to 40 hex (compared in lower case) and `alpha_dirty` equal to `clean`;
      4. `selfreload_source_clone` in `<seat_home>/config.json` is an absolute path to a git repository;
      5. `verify_tag(clone, <the selected deploy tag>, pin, seat_home)` passes (its refusals pass through; a tag
         that is not in that clone has its own reason);
      6. the signed `commit:` starts with `alpha_sha`;
      7. the `tier` in `<seat_home>/marketplace/plugins/engram/.engram-build-manifest.json` equals
         the signed `tier:` (an early, clear refusal; the digest is the binding, and it covers the manifest);
      8. `tree_digest(<that root>)` equals the signed `digest:`. The signed side is one digest, not a
         per-file list, so the refusal gives both digests and cannot name the differing paths.

    `alpha_tag`, `alpha_sha` and the configured clone are agent-writable SELECTORS: they choose
    what to verify, and the tag signature is the evidence. Because the selectors are agent-writable,
    a seat can point them at an OLDER signed tag and pass the gate with that older signed tree;
    that is a legitimate rollback of a signed release, not a break of the binding. The gate claims
    "this folder is a tree the key signed", never "this is the newest release"; it has no freshness
    control.

No network. Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple

# The pinned release keys: primary-key fingerprint -> the holder's seat name. The shipped state is the two
# holder keys below, installed by hand on 2026-12-10 (the gate cannot install its own pin); an explicitly
# empty pin is still refused, so a tree edited back to `{}` turns `gate` off rather than opening it.
#
# Two holders, each with a key of their OWN (never a copy). EITHER key verifies a release: a git tag carries one
# signature, so "either" is the shape, not a threshold. Each entry is the PRIMARY key's fingerprint (40 or 64 hex);
# the fingerprint of a signing subkey will not verify. The key is compared with VALIDSIG's field 10 (the primary
# key's fingerprint); if gpg prints a line too short to carry it, with field 1 (the signing key's own), so a
# subkey-signed tag then refuses and only a tag signed by the primary itself verifies. The holder is a seat name
# in the shape the annotation's `tester` uses. A key is retired by deleting its entry ALONE, in a release signed
# by the surviving key (older tags are not re-verified). One entry is a valid pin. The pin is validated inside
# `verify_tag` and `run_gate` (never at import: `digest` is the build path and does not use it).
# The constant is in agent-editable code: it binds tag and key substitution for an unedited tree and
# is no control against an agent that can write the plugin tree.
# The gate cannot install or rotate its own pin: the helper runs from the OLD tree and checks the NEW
# tree against the OLD pin. So the first pins are installed by hand, outside the gate, and every later
# change needs a manual step or a reviewed release signed by a surviving key.
PINNED_KEYS: dict[str, str] = {
    "5891E4EE631B3BD5225A505BB3A47E03BD43A94A": "zephyr",
    "9824A06B7C711A242663B2A756C24FF1D0FDAC5F": "ariadne",
}

# The three accepted tag names. `fullmatch` only: no trailing LF, no trailing space, no suffix.
# The signed release candidate `vX.Y.Z-rcN` is the soak state; the final `vX.Y.Z` is not accepted.
SOAK_TAG_NAME = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-rc[0-9]+")
BASE_TAG_NAME = re.compile(r"deploy/[0-9]{4}-[0-9]{2}-[0-9]{2}")
GREEN_TAG_NAME = re.compile(r"deploy/[0-9]{4}-[0-9]{2}-[0-9]{2}-green")
# The annotation's key lines: a known key, then exactly `: ` and a value of this shape.
ANNOTATION_VALUE = {
    "tester": re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}"),
    # 40 hex (SHA-1 repository) or 64 hex (SHA-256); the value must still equal what the tag points at
    "commit": re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}"),
    "tree": re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}"),
    "digest": re.compile(r"[0-9a-f]{64}"),
    "tier": re.compile(r"essential|convenience|dev"),
}
KNOWN_KEY_LINE = re.compile(r"(tester|commit|tree|digest|tier):")
SIGNATURE_BLOCK = re.compile(r"^-----BEGIN [A-Z0-9 ]+-----$", re.MULTILINE)
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
FINGERPRINT = re.compile(r"(?:[0-9A-Fa-f]{40}|[0-9A-Fa-f]{64})")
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
        # Written by the engine itself when it loads a mod; its content follows the Claude Code version.
        if is_dir and name == b"types" and rel_b.rsplit(b"/", 1)[-1] == b".claude-plugin":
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


def _row_parts(line: bytes) -> tuple[bytes, str]:
    """A digest row `<sha256> <octal mode> <path>` -> (path, '<sha256> <mode>')."""
    sha, mode, path = line.split(b" ", 2)
    return path, f"{sha.decode()} {mode.decode()}"


def diff_entries(rows_a: list[bytes], rows_b: list[bytes], label_a: str, label_b: str) -> list[str]:
    """One line per path that is missing on a side or whose `<sha256> <mode>` differs, sorted bytewise.

    Paths, hashes and modes only: never a file's content."""
    a = dict(_row_parts(r) for r in rows_a)
    b = dict(_row_parts(r) for r in rows_b)
    out = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) != b.get(path):
            out.append(f"{os.fsdecode(path)}: {label_a}={a.get(path, 'absent')} {label_b}={b.get(path, 'absent')}")
    return out


DIFF_SHOWN = 20


def bounded_entries(entries: list[str]) -> str:
    """At most DIFF_SHOWN entries, indented, then `and N more`."""
    lines = ["  " + e for e in entries[:DIFF_SHOWN]]
    if len(entries) > DIFF_SHOWN:
        lines.append(f"  and {len(entries) - DIFF_SHOWN} more")
    return "\n".join(lines)


def rows_digest(lines: list[bytes]) -> str:
    """sha256 of the rows joined with LF, with ONE trailing LF after the last row."""
    return hashlib.sha256(b"".join(line + b"\n" for line in lines)).hexdigest()


def tree_digest(root: str | bytes) -> str:
    return rows_digest(tree_rows(root))


# --------------------------------------------------------------------------- git


def _git(repo: str, *args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    # No GIT_* variable of the caller reaches git (GIT_DIR, GIT_WORK_TREE, GIT_OBJECT_DIRECTORY,
    # GIT_ALTERNATE_OBJECT_DIRECTORIES, GIT_CONFIG_*, GIT_EXEC_PATH, ...): each could redirect which
    # repository or which configuration decides the verdict. Global and system config are off too.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update({"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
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
    # `git -C <dir>` walks UP to a parent repository when <dir> is not itself one. The repository git
    # found must keep its git dir inside <repo>, or a plain subdirectory would be read as the parent.
    gitdir = _git_text(repo, "rev-parse", "--absolute-git-dir")
    real_repo, real_git = os.path.realpath(repo), os.path.realpath(gitdir)
    try:
        inside = os.path.commonpath([real_repo, real_git]) == real_repo
    except ValueError:
        inside = False
    if not inside:
        raise Refused("the git dir of the repository found from <repo> is not inside <repo>: refused")


def seat_identity(seat_home: str | None) -> str:
    """This seat's own name: config.json `agent_name` in `seat_home`, the seat's ENGRAM home.

    The one place this repo records a seat's name for ENGRAM; no other source is consulted
    (not $USER, not $LOGNAME, no environment variable). Anything missing, relative (it would
    resolve against the calling process's cwd), unreadable, empty or not a string gives "".

    HONEST LIMIT: this file is agent-editable, so an agent on the seat can claim to be the
    tester. That bounds an accident and leaves a trace in the record. It is not a fleet control:
    widening the tagged state to another seat needs the release key (the tester name is in
    the signed annotation), and a seat that claims the name early only upgrades itself.
    Green and soak, the any-seat states, need no identity.
    """
    if not seat_home or not os.path.isabs(seat_home):
        return ""
    try:
        with open(os.path.join(seat_home, "config.json"), "rb") as fh:
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        return ""
    value = data.get("agent_name") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def parse_annotation(raw: bytes) -> dict[str, str]:
    """The key lines of a tag object's SIGNED message. Call ONLY after the signature verified."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise Refused("annotation: the tag message is not valid UTF-8") from err
    _headers, sep, message = text.partition("\n\n")  # object/type/tag/tagger lines end at the first blank line
    if not sep:
        raise Refused("annotation: the tag has no message")
    block = SIGNATURE_BLOCK.search(message)
    if block:
        message = message[: block.start()]  # nothing from the signature block on is signed text
    found: dict[str, str] = {}
    for line in message.split("\n"):  # split on LF only: a CR stays in the line and fails the value pattern
        known = KNOWN_KEY_LINE.match(line)
        if not known:
            continue  # prose and unknown keys: ignored, never trusted, never printed
        key = known.group(1)
        if key in found:
            raise Refused(f"annotation: duplicate key {key}")
        value = line[len(key) + 2 :] if line.startswith(f"{key}: ") else None
        if value is None or not ANNOTATION_VALUE[key].fullmatch(value):
            raise Refused(f"annotation: malformed {key} line")
        found[key] = value
    return found


def tag_object_name(raw: bytes) -> str:
    """The `tag <name>` header of a tag object (the headers end at the first blank line)."""
    head = raw.split(b"\n\n", 1)[0]
    for line in head.split(b"\n"):
        if line.startswith(b"tag "):
            return line[4:].decode("utf-8", "replace")
    return ""


class Release(NamedTuple):
    tag: str
    tree: str
    commit: str
    state: str  # "tagged", "green" or "soak"
    tester: str | None  # the annotation's tester, tagged state only
    annotation_digest: str
    tier: str  # "essential", "convenience" or "dev", from the signed annotation
    signer: str  # the pinned holder whose key verified the signature (from the pin, never from the annotation)


def parse_pin_argument(text: str) -> list[tuple[str, str]]:
    """The `verify-tag` pin argument: comma-separated `<fingerprint>=<holder>` entries -> pairs, in order.
    A blank argument is no entry (it refuses as an empty pin); an entry without `=` is malformed."""
    if not text.strip():
        return []
    pairs = []
    for entry in text.split(","):
        fingerprint, sep, holder = entry.partition("=")
        if not sep:
            raise Refused("pin entry is not <fingerprint>=<holder>")
        pairs.append((fingerprint, holder))
    return pairs


def _pinned_keys(raw) -> dict[str, str]:
    """Validate a pin (a mapping, or a list of (fingerprint, holder) pairs) -> {UPPER fingerprint: holder}.
    Shared by `verify_tag` and `run_gate`, called only there: a bad pin refuses the two commands that depend on
    it and leaves `digest`, `diff` and `export-and-compare` working. Refused: an empty pin, a fingerprint that is
    not 40 or 64 hex, a holder that is not a seat name, and the same fingerprint twice (case-normalized)."""
    pairs = list(raw.items()) if isinstance(raw, dict) else list(raw)
    if not pairs:
        raise Refused("empty pin: nothing to verify a signature against")
    keys: dict[str, str] = {}
    for fingerprint, holder in pairs:
        if not isinstance(fingerprint, str) or not FINGERPRINT.fullmatch(fingerprint):
            raise Refused("fingerprint is not a hex key fingerprint")
        if not isinstance(holder, str) or not ANNOTATION_VALUE["tester"].fullmatch(holder):
            raise Refused("a pinned holder is not a seat name")
        if fingerprint.upper() in keys:
            raise Refused("the same fingerprint is pinned twice")
        keys[fingerprint.upper()] = holder
    return keys


MAX_NAMED_TAGS = 5  # the record is agent-writable: a refusal names at most this many candidates, then "and K more"
DEPLOYABLE_TAG = re.compile(r"(v|deploy/)")  # the installer's deployable predicate (deploy_tag.py)


def _named_bounded(names: list[str]) -> str:
    """The candidates a refusal names: at most MAX_NAMED_TAGS, each cut and quoted, then `and K more`."""
    shown = ", ".join(repr(p[:64]) for p in names[:MAX_NAMED_TAGS])
    more = f" and {len(names) - MAX_NAMED_TAGS} more" if len(names) > MAX_NAMED_TAGS else ""
    return shown + more


def select_deploy_tag(raw: str) -> str:
    """The deploy record's `alpha_tag` is the comma-joined set of deployable tags at the installed commit, so a release
    commit lists its `v*` tags beside the signed `deploy/*` tag (#5248). Split on commas, trim, drop empty parts; every
    part must be deployable (`v*` or `deploy/*`); exactly one must be a deploy tag name this gate accepts, with ONE exception
    (#5256): exactly two deploy names that are `deploy/D` and `deploy/D-green` for the same D (the optional tagged state
    before green names one commit twice) are one deployable state, and the GREEN name is returned, in whatever order the
    record lists them. Any other two (different dates, two greens, two bases, a repeat), three or more, or none, is a
    refusal; order never decides. A record with NO `deploy/` part at all is read for a release candidate instead
    (#5618): exactly one `vX.Y.Z-rcN` name is returned, two or more refuse. Any `deploy/` part, accepted or not, keeps
    the rc names plain `v*` parts. The record is agent-writable, so anything echoed is bounded."""
    parts = [p.strip() for p in raw.split(",")]
    parts = [p for p in parts if p]
    if not parts:
        raise Refused("the deploy record has no tag: alpha_tag is missing")
    for part in parts:
        if not DEPLOYABLE_TAG.match(part):
            raise Refused(f"the deploy record lists a part that is not a deployable tag (v* or deploy/*): {part[:64]!r}")
    if not any(p.startswith("deploy/") for p in parts):
        candidates = [p for p in parts if SOAK_TAG_NAME.fullmatch(p)]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            raise Refused(f"the deploy record lists more than one release candidate tag: {_named_bounded(candidates)}")
    found = [p for p in parts if BASE_TAG_NAME.fullmatch(p) or GREEN_TAG_NAME.fullmatch(p)]
    if not found:
        raise Refused(f"the deploy record lists no deploy tag (deploy/YYYY-MM-DD or deploy/YYYY-MM-DD-green): {raw[:200]!r}")
    if len(found) == 2:
        bases = [p for p in found if BASE_TAG_NAME.fullmatch(p)]
        greens = [p for p in found if GREEN_TAG_NAME.fullmatch(p)]
        # One deployable state with two names: deploy/D and deploy/D-green for the SAME D (#5256). Green is the state
        # that is deployed, whatever order the record lists them in.
        if len(bases) == 1 and len(greens) == 1 and greens[0] == bases[0] + "-green":
            return greens[0]
    if len(found) > 1:
        raise Refused(f"the deploy record lists more than one deploy tag: {_named_bounded(found)}")
    return found[0]


def verify_tag(repo: str, name: str, pin, seat_home: str | None = None) -> Release:
    """`pin`: fingerprint -> holder (see PINNED_KEYS). EITHER pinned key verifies; the matched holder rides on the
    Release as `signer`. In the tagged state, after the signature verifies and the annotation parses, and BEFORE
    the seat-identity check: a tag whose `tester` is the signing holder's own seat is refused (a holder never
    signs a release its own seat tests). The soak state (`vX.Y.Z-rcN`) needs no tester line and no seat identity;
    a tester line on it is ignored, and every other check is the same."""
    keys = _pinned_keys(pin)
    if BASE_TAG_NAME.fullmatch(name):
        state = "tagged"
    elif GREEN_TAG_NAME.fullmatch(name):
        state = "green"
    elif SOAK_TAG_NAME.fullmatch(name):
        state = "soak"
    else:
        raise Refused("tag name must match deploy/YYYY-MM-DD, deploy/YYYY-MM-DD-green or vX.Y.Z-rcN")
    _need_repo(repo)
    # Resolve the name ONCE. From here on only the object id is named.
    found = _git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{name}")
    if found.returncode != 0:
        raise Refused(f"tag {name} not found in the repository")
    tag_id = found.stdout.decode("utf-8", "replace").strip()
    if not OBJECT_ID.fullmatch(tag_id):
        raise Refused("tag did not resolve to an object id")
    if _git_text(repo, "cat-file", "-t", tag_id) != "tag":
        raise Refused("tag is not an annotated tag object (a lightweight tag is refused)")
    if _git_text(repo, "cat-file", "-t", f"{tag_id}^{{}}") != "commit":
        raise Refused("tag does not peel to a commit")
    v = _git(repo, "verify-tag", "--raw", tag_id)
    status = (v.stdout + b"\n" + v.stderr).decode("utf-8", "replace")
    good = False
    signer: str | None = None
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
            primary = (parts[10] if len(parts) >= 11 else parts[1]).upper()
            if primary in keys and signer is None:
                signer = keys[primary]
    if v.returncode != 0 or not (good and signer is not None):
        raise Refused("signature is not a good signature by a pinned key")
    # The signature verified: only now is the annotation read.
    raw = _git(repo, "cat-file", "tag", tag_id)
    if raw.returncode != 0:
        raise Refused("annotation: the tag object could not be read")
    # The signed object carries its own `tag <name>` header. A ref is unsigned data: without this a
    # signed object for an old release could be pointed at by a new ref name and replayed.
    own_name = tag_object_name(raw.stdout)
    if own_name != name:
        raise Refused(f"the signed tag object is named {own_name or '(nothing)'}, not {name}: refused")
    fields = parse_annotation(raw.stdout)
    for key in ("commit", "tree", "digest", "tier") + (("tester",) if state == "tagged" else ()):
        if key not in fields:
            raise Refused(f"annotation: missing {key} line")
    tree_id = _git_text(repo, "rev-parse", "--verify", f"{tag_id}^{{tree}}")
    if not OBJECT_ID.fullmatch(tree_id):
        raise Refused("tag did not peel to a tree id")
    commit_id = _git_text(repo, "rev-parse", "--verify", f"{tag_id}^{{commit}}")
    if fields["commit"] != commit_id:
        raise Refused("annotation: commit is not the commit the tag points at")
    if fields["tree"] != tree_id:
        raise Refused("annotation: tree is not the tree the tag points at")
    tester = None
    if state == "tagged":
        tester = fields["tester"]
        if tester == signer:
            raise Refused(f"the key that signed is holder {signer}, and the tag names {signer} as tester: refused")
        mine = seat_identity(seat_home)
        if not mine or mine != tester:  # exact, case-sensitive, never a substring; no identity is not the tester
            raise Refused("tagged, not green: this release is only taken by the seat its tag annotation names as tester")
    return Release(tag_id, tree_id, commit_id, state, tester, fields["digest"], fields["tier"], signer)


def format_gate_success(rel: Release, installed_digest: str) -> str:
    """The ONE place the gate's exit-0 stdout is written (`run_gate` returns it and `gate` prints it). `digest` is what this seat's installed tree digested to; `annotation_digest`
    is what the signed tag annotation carries. The mod parses exactly these keys (fixtures/gate-success-*.txt
    pin the bytes on both sides)."""
    lines = [f"ref={rel.tag}", f"digest={installed_digest}", f"annotation_digest={rel.annotation_digest}", f"state={rel.state}"]
    if rel.tester is not None:
        lines.append(f"tester={rel.tester}")
    lines.append(f"signer={rel.signer}")
    return "".join(line + "\n" for line in lines)


# --------------------------------------------------------------------------- gate

ALPHA_SHA = re.compile(r"[0-9a-f]{7,40}")
BUILD_MANIFEST = ".engram-build-manifest.json"
GATE_USAGE = "usage: selfreload_check.py gate <update|reload> --seat-home <absolute dir> --mod-root <absolute dir>"
# The mod folder inside the installed plugin tree, under the seat home: the one place the helper and the mod may run from.
INSTALLED_MOD = ("marketplace", "plugins", "engram", "tools", "engram-selfreload")


def _read_record(path: str) -> dict[str, str]:
    """`key=value` lines of the deploy record. A key that appears twice is ambiguous: refused."""
    try:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8")
    except (OSError, ValueError) as err:
        raise Refused("the deploy record is missing or unreadable (.deployed-version)") from err
    record: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        if key in record:
            raise Refused(f"the deploy record is ambiguous: {key} appears more than once")
        record[key] = value.strip()
    return record


def run_gate(step: str, seat_home: str | None, pin, mod_root: str | None = None) -> str:
    """The content gate in front of `update` and `reload`: the success text, or `Refused`.

    The pin is a PARAMETER so a test can pass its own; `main()` passes PINNED_KEYS and the command line has no
    way to pass another. The first failure refuses, in the order of the module docstring.
    """
    if not pin:
        raise Refused("no pinned release key is set: update and reload are refused")
    _pinned_keys(pin)  # a malformed or duplicate entry refuses here, before any seat or tag work
    if step not in ("update", "reload"):
        raise Refused(GATE_USAGE)
    if not seat_home:
        raise Refused(f"no seat home was given: {GATE_USAGE}")
    if not os.path.isabs(seat_home):
        raise Refused("the seat home is not an absolute path")
    if not os.path.isdir(seat_home):
        raise Refused("the seat home does not exist")
    # The helper that judges the tree and the mod that calls it must be the installed (digested) tree's own: a copy
    # elsewhere (a plugin cache copy) is not covered by the digest, so an edit to it would change nothing the gate sees.
    if mod_root is None:
        raise Refused(f"no mod root was given: {GATE_USAGE}")
    if not os.path.isabs(mod_root):
        raise Refused("the mod root is not an absolute path")
    installed_mod = os.path.realpath(os.path.join(seat_home, *INSTALLED_MOD))
    if os.path.realpath(mod_root) != installed_mod:
        raise Refused(f"the mod runs from {os.path.realpath(mod_root)}, not from the installed tree ({installed_mod})")
    own = os.path.realpath(__file__)
    want = os.path.realpath(os.path.join(installed_mod, "bin", "selfreload_check.py"))
    if own != want:
        raise Refused(f"the helper runs from {own}, not from the installed tree ({want})")
    record = _read_record(os.path.join(seat_home, ".deployed-version"))
    alpha_tag = record.get("alpha_tag", "")
    if not alpha_tag:
        raise Refused("the deploy record has no tag: alpha_tag is missing")
    if alpha_tag == "none":
        raise Refused("the deploy record names no release: alpha_tag is none")
    alpha_sha = record.get("alpha_sha", "").lower()
    if not record.get("alpha_sha"):
        raise Refused("the deploy record has no commit: alpha_sha is missing")
    if not ALPHA_SHA.fullmatch(alpha_sha):
        # Echo the value, bounded and quoted: the record is agent-writable.
        raise Refused(f"the deploy record's alpha_sha is not 7 to 40 hex: {record.get('alpha_sha', '')[:64]!r}")
    if record.get("alpha_dirty") != "clean":
        raise Refused("the deploy record says the install was not from a clean tree: alpha_dirty is not clean")
    try:
        with open(os.path.join(seat_home, "config.json"), "rb") as fh:
            config = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError) as err:
        raise Refused("the seat's config.json is missing or unreadable") from err
    if not isinstance(config, dict):
        raise Refused("the seat's config.json is not a JSON object")
    clone = config.get("selfreload_source_clone")
    if clone is None:
        raise Refused("selfreload_source_clone is not set in config.json")
    if not isinstance(clone, str):
        raise Refused("selfreload_source_clone is not a string")
    if not clone:
        raise Refused("selfreload_source_clone is empty")
    if not os.path.isabs(clone):
        raise Refused("selfreload_source_clone is not an absolute path")
    try:
        _need_repo(clone)
    except Refused as why:
        raise Refused(f"selfreload_source_clone is not a git repository ({why})") from why
    rel = verify_tag(clone, select_deploy_tag(alpha_tag), pin, seat_home)
    if not rel.commit.lower().startswith(alpha_sha):
        raise Refused("the signed commit differs from the installed record (alpha_sha)")
    root = os.path.join(seat_home, "marketplace", "plugins", "engram")
    try:
        with open(os.path.join(root, BUILD_MANIFEST), "rb") as fh:
            manifest = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError) as err:
        raise Refused(f"the build manifest is missing or unreadable ({BUILD_MANIFEST})") from err
    installed_tier = manifest.get("tier") if isinstance(manifest, dict) else None
    if not isinstance(installed_tier, str) or not installed_tier:
        raise Refused("the build manifest has no tier")
    if installed_tier != rel.tier:
        raise Refused(f"installed tier {installed_tier}, signed tier {rel.tier}")
    installed = tree_digest(root)
    if installed != rel.annotation_digest:
        # The signed side is one digest, not a per-file list: the differing paths cannot be named from it.
        raise Refused(f"the installed tree differs from the signed digest (installed {installed}, signed {rel.annotation_digest})")
    return format_gate_success(rel, installed)


def export_tree(repo: str, tree_id: str, dest: str) -> None:
    """Export the tree object `tree_id` into `dest` (a fresh directory). By id only.

    NOT through `git archive`: it honours the repository's own attributes (export-ignore,
    export-subst), which live in an agent-writable file and would change the bytes. The tree is
    walked with `ls-tree -r -z` and every blob is read raw with `cat-file blob <id>`. Modes are
    100644 and 100755 only; a symlink (120000) or submodule (160000) refuses.
    """
    if not OBJECT_ID.fullmatch(tree_id):
        raise Refused("tree id must be a full hex object id")
    _need_repo(repo)
    if _git_text(repo, "cat-file", "-t", tree_id) != "tree":
        raise Refused("that id is not a tree")
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", tree_id)
    if listing.returncode != 0:
        raise Refused(f"git ls-tree failed: {listing.stderr.decode('utf-8', 'replace').strip()[:200]}")
    root = os.path.realpath(dest)
    try:
        for entry in listing.stdout.split(b"\0"):
            if not entry:
                continue
            meta, tab, raw_path = entry.partition(b"\t")
            fields = meta.split(b" ")
            if not tab or len(fields) != 3:
                raise Refused("git ls-tree printed a line that cannot be read")
            mode, kind, blob_id = fields[0].decode("ascii", "replace"), fields[1], fields[2].decode("ascii", "replace")
            shown = os.fsdecode(raw_path)
            parts = shown.split("/")
            if shown.startswith("/") or any(p in ("", ".", "..") for p in parts):
                raise Refused(f"unsafe path in export: {shown!r}")
            if mode == "120000":
                raise Refused(f"symlink in the tree refused: {shown!r}")
            if mode == "160000" or kind == b"commit":
                raise Refused(f"submodule in the tree refused: {shown!r}")
            if mode not in ("100644", "100755") or kind != b"blob" or not OBJECT_ID.fullmatch(blob_id):
                raise Refused(f"not a regular file in the tree: {shown!r} ({mode})")
            blob = _git(repo, "cat-file", "blob", blob_id)
            if blob.returncode != 0:
                raise Refused(f"could not read blob for {shown!r}: {blob.stderr.decode('utf-8', 'replace').strip()[:200]}")
            target = os.path.join(root, *parts)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(blob.stdout)
            os.chmod(target, 0o755 if mode == "100755" else 0o644)
    except OSError as err:
        raise Refused(f"export failed: {err}") from err


def export_and_compare(repo: str, tree_id: str, installed: str) -> tuple[str, str, list[str]]:
    """-> (exported digest, installed digest, the differing paths; empty when equal)."""
    installed_rows = tree_rows(installed)
    tmp = tempfile.mkdtemp(prefix="selfreload-export-")
    try:
        export_tree(repo, tree_id, tmp)
        exported_rows = tree_rows(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rows_digest(exported_rows), rows_digest(installed_rows), diff_entries(exported_rows, installed_rows, "tag", "installed")


# --------------------------------------------------------------------------- CLI


def _usage() -> Refused:
    return Refused(
        "usage: selfreload_check.py digest <root> [--lines] | verify-tag <repo> <tag> <fingerprint>=<holder>[,<fingerprint>=<holder>...] [--seat-home <dir>] | "
        "export-and-compare <repo> <tree-id> <installed-root> | diff <rootA> <rootB> | gate <update|reload> --seat-home <absolute dir> --mod-root <absolute dir>"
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
            seat_home = None
            if len(args) == 5 and args[3] == "--seat-home":
                seat_home = args[4]
                args = args[:3]
            if len(args) != 3:
                raise _usage()
            rel = verify_tag(args[0], args[1], parse_pin_argument(args[2]), seat_home)
            print(f"tag={rel.tag}")
            print(f"tree={rel.tree}")
            print(f"commit={rel.commit}")
            print(f"state={rel.state}")
            if rel.tester is not None:
                print(f"tester={rel.tester}")
            print(f"annotation_digest={rel.annotation_digest}")
            print(f"signer={rel.signer}")
        elif cmd == "export-and-compare":
            if len(args) != 3:
                raise _usage()
            exported, installed, differing = export_and_compare(args[0], args[1], args[2])
            print(f"exported={exported}")
            print(f"installed={installed}")
            if exported != installed:
                raise Refused("the installed tree differs from the tagged tree\n" + bounded_entries(differing))
        elif cmd == "diff":
            if len(args) != 2:
                raise _usage()
            rows_a, rows_b = tree_rows(args[0]), tree_rows(args[1])
            entries = diff_entries(rows_a, rows_b, "a", "b")
            for entry in entries:
                print(entry)
            if entries:
                raise Refused(f"the two trees differ in {len(entries)} path(s)")
        elif cmd == "gate":
            # `gate <step> --seat-home <dir> --mod-root <dir>` and nothing else: there is no way to name a key here.
            seat_home = None
            mod_root = None
            if len(args) == 5 and args[1] == "--seat-home" and args[3] == "--mod-root":
                seat_home, mod_root = args[2], args[4]
                args = args[:1]
            elif len(args) == 3 and args[1] == "--seat-home":
                seat_home = args[2]
                args = args[:1]
            if len(args) != 1 or args[0] not in ("update", "reload"):
                raise _usage()
            sys.stdout.write(run_gate(args[0], seat_home, PINNED_KEYS, mod_root))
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
