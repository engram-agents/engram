#!/usr/bin/env python3
"""ENGRAM Diagnostic CLI — raw access to agent-facing-stripped fields.

Fields like `embedding`, `confidence_history`, `content_hash`, and `git_sha`
are stripped from MCP tool returns (issue #358) because they are opaque to
agent reasoning. This script provides direct DB access to those fields when
genuinely needed for debugging.

Usage:
    python inspect_raw.py <node_id>
        List available raw fields for the node (those stripped from MCP returns).

    python inspect_raw.py <node_id> --field <name>
        Print the raw value of a specific stripped field.

    python inspect_raw.py <node_id> --field embedding --json
        Print the value as JSON (useful for piping to other tools).

Available stripped fields:
    embedding          384-float JSON array (cosine similarity target)
    confidence_history List of {timestamp, value, reason} dicts
                       (first entries written before #3994 for conjectures
                       and axioms use the key `confidence` instead of `value`)
    content_hash       SHA-256 of the source file content (file:// obs only)
    git_sha            Git commit SHA when the file was read (file:// obs only)
    parsed_metadata    Full parsed metadata dict (superset of metadata string)

    python inspect_raw.py --audit-evidence [--map OLD=NEW]... [--search-root DIR]...
        Read-only audit of observations whose file:// evidence is no longer a regular file (#2474).

Honors ENGRAM_HOME environment variable (same pattern as server.py).
Does NOT honor the #348 hardcoded-path bug — uses the env-var correctly.

The dead-evidence audit (#2474). It changes nothing: no node, no access refresh, no file, in the store or in
a searched tree. "Dead" means the cited path is not a regular file now. Looked at, and nothing else: the cited
path rewritten by each --map prefix; for the git pin, the repository holding the nearest directory of the
cited path that still exists; the repositories and files under each --search-root, and the repository holding
that root. Symlinked files and directories under a root are not followed, but a repository under a root may
keep its objects elsewhere. Each dead observation gets one class, ranked over all those places:
  verifies_at_pin  the quote is in the blob at the stored git_sha (and, when a content_hash is stored, the
                   blob's sha256 is that hash), or in a file whose sha256 is the stored content_hash
  candidate_only   no pin verified, but the quote is in the blob at the stored git_sha whose sha256 is not the
                   stored content_hash (the reason says so), or else in a file found through --map or
                   --search-root. For a person to look at; never a basis for a repair
  unrecoverable    the rest, with a reason
Limits: an unreadable or corrupt git object, or an unreadable .git, is not counted. Without a stored
content_hash, a suffix match can name another file with the same line.
Output is one JSON object: population counts, the roots and maps used (each map with the number of dead paths
its OLD matched), the number of paths that could not be read and of git calls that could not complete, one row
per dead observation. Exit 0 when the audit ran, whatever it found; 2 usage; 3 the store could not be read or
git could not be run (stdout empty). The owner read is not paged: with the flag ON a store whose rows pass the
owner's 8 MiB response cap exits 3.

Reading the store (#2652, tools-7): apart from the audit, the tool reads ONE row, through the shared owner-read helper
(tools/_owner_read.py). Behind engramd.inspect_raw_reads_via_owner (default OFF) the read goes to the
engramd owner; with the flag OFF the store is opened mode=ro. Neither path holds a write-capable handle.
With the flag ON and the owner down, refusing or answering malformed, the tool exits 3 with an empty
stdout and one stderr line (it never says "not found" and never falls back to a direct open). Exit
codes: 0 ok, 1 node or store not found (or an unknown field), 2 usage (argparse), a RELATIVE ENGRAM_HOME
(refused with one stderr line, as everywhere in the repo, alpha #3863) or a node id that is not valid UTF-8
(it cannot name a node; refused before any read; the flag does not matter for either), 3 the row could
not be read honestly (flag ON: owner down, refusing or answering malformed; flag OFF: a store that exists but cannot be read as a
store, #3954; either flag: a row that does not fit the node schema).

Examples:
    ENGRAM_HOME=/tmp/test-engram python inspect_raw.py ob_NNNN
    python inspect_raw.py dv_NNNN --field confidence_history
    python inspect_raw.py ob_NNNN --field embedding | python -c "import json,sys; v=json.load(sys.stdin); print(f'len={len(v)}, first5={v[:5]}')"
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

# Locate the shared tools helper: support both "run as module" and direct invocation (same pattern as
# tools/weakest_load_bearing.py and tools/cohort_dispatch.py).
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import _owner_read as owner_read  # noqa: E402

# The ENGRAM home has ONE definition: owner_read.engram_home() (#3863). A relative value must not raise at import
# (the importing tests and `--help` still work): _get_row refuses it (live, one stderr line, exit 2) before any
# read, and until then the constants point below a file (/dev/null), where nothing can be opened or created.
try:
    DATA_DIR = owner_read.engram_home()
except ValueError:
    DATA_DIR = Path("/dev/null/engram-home-refused")
DB_PATH = DATA_DIR / "knowledge.db"

# Columns that exist as top-level fields in the nodes table.
_TABLE_STRIPPED_COLS = frozenset({
    "embedding",
    "confidence_history",
})

# Keys inside the metadata JSON blob that are stripped from MCP returns.
_METADATA_STRIPPED_KEYS = frozenset({
    "content_hash",
    "git_sha",
})

# Synthetic field assembled at runtime (not a column or metadata key).
_SYNTHETIC_FIELDS = frozenset({
    "parsed_metadata",
})

ALL_STRIPPED_FIELDS = _TABLE_STRIPPED_COLS | _METADATA_STRIPPED_KEYS | _SYNTHETIC_FIELDS


# The one statement the tool sends, registered byte for byte in src/engram/engramd_read_templates.json under
# the site tools/inspect_raw.py:read_row. The tool reads exactly: type, metadata (content_hash, git_sha,
# parsed_metadata), the stripped table columns, and id for the WHERE. The row dict is built BY POSITION from
# _ROW_COLUMNS: the owner's read connection has no row_factory, so sqlite3.Row names are never available.
_ROW_COLUMNS = ("id", "type", "embedding", "confidence_history", "metadata")
_ROW_SQL = "SELECT id, type, embedding, confidence_history, metadata FROM nodes WHERE id = ?"

# The audit's one statement (#2474), registered the same way under tools/inspect_raw.py:read_audit_rows. Every
# observation is a row (the population), and the url, quote and metadata travel only for file:// evidence, so
# the answer stays small under the owner's response cap.
_AUDIT_COLUMNS = ("id", "status", "is_current", "source_url", "quoted_text", "metadata")
_AUDIT_SQL = (
    "SELECT o.id, o.status, o.is_current, "
    "CASE WHEN substr(e.source_url, 1, 7) = 'file://' THEN e.source_url END, "
    "CASE WHEN substr(e.source_url, 1, 7) = 'file://' THEN o.quoted_text END, "
    "CASE WHEN substr(e.source_url, 1, 7) = 'file://' THEN o.metadata END "
    "FROM nodes o LEFT JOIN nodes e ON e.id = o.evidence_id AND e.type = 'evidence' "
    "WHERE substr(o.type, 1, 12) = 'observation_' ORDER BY o.id"
)

_NEVER_EMPTY_ROW = "Not answering 'node not found': that would read as the node not existing in the store."
_NEVER_EMPTY_AUDIT = "Not answering with a report: an empty one would read as a graph with no dead evidence."

OWNER_FLAG_KEY = "inspect_raw_reads_via_owner"
OWNER_READ_FAILED_EXIT = 3  # 1 means "node not found" and stays that; argparse uses 2
BAD_HOME_EXIT = 2  # a relative ENGRAM_HOME: a misconfigured call, refused before any read (argparse's code too)
BAD_ID_EXIT = BAD_HOME_EXIT  # a node id that is not valid UTF-8: the same kind of refusal (a bad call, before any read)


class InspectRawOwnerReadError(RuntimeError):
    """The owner could not give the node's row (flag ON), or gave a row that does not fit. Raised instead of
    returning None: None reads downstream as "the node is not in the store", an answer the store never gave."""


def _owner_spec(never_empty: str = _NEVER_EMPTY_ROW) -> "owner_read.OwnerReadSpec":
    return owner_read.OwnerReadSpec(
        flag_key=OWNER_FLAG_KEY,
        error_cls=InspectRawOwnerReadError,
        home=owner_read.engram_home(),
        never_empty=never_empty,
    )


def _is_str_or_none(cell) -> bool:
    return cell is None or isinstance(cell, str)


def _checked_row(rows, node_id: str) -> "dict | None":
    """The one row as a dict keyed by _ROW_COLUMNS, or None for zero rows. Anything that does not fit raises
    ValueError (the caller turns it into the typed error): more than one row, a row that is not exactly
    len(_ROW_COLUMNS) cells, an id that is not the requested one, a non-str type, a non-str-or-None other cell."""
    if not isinstance(rows, (list, tuple)):
        raise ValueError("the answer is not a list of rows")
    if len(rows) == 0:
        return None
    if len(rows) > 1:
        raise ValueError(f"{len(rows)} rows for one id")
    row = rows[0]
    if isinstance(row, (str, bytes)) or not isinstance(row, (list, tuple)) or len(row) != len(_ROW_COLUMNS):
        raise ValueError(f"the row is not {len(_ROW_COLUMNS)} cells")
    cells = dict(zip(_ROW_COLUMNS, row))
    if not isinstance(cells["id"], str) or cells["id"] != node_id:
        raise ValueError("the row's id is not the requested id")
    if not isinstance(cells["type"], str):
        raise ValueError("the row's type is not a string")
    for name in ("embedding", "confidence_history", "metadata"):
        if not _is_str_or_none(cells[name]):
            raise ValueError(f"the row's {name} is neither text nor NULL")
    return cells


def _checked_audit_rows(rows) -> list:
    """The audit's rows as dicts. A shape that does not fit raises ValueError, as _checked_row does."""
    if not isinstance(rows, (list, tuple)):
        raise ValueError("the answer is not a list of rows")
    out, seen = [], set()
    for row in rows:
        if isinstance(row, (str, bytes)) or not isinstance(row, (list, tuple)) or len(row) != len(_AUDIT_COLUMNS):
            raise ValueError(f"a row is not {len(_AUDIT_COLUMNS)} cells")
        cells = dict(zip(_AUDIT_COLUMNS, row))
        if not isinstance(cells["id"], str) or cells["id"] in seen:
            raise ValueError("a row's id is not a string, or is repeated")
        seen.add(cells["id"])
        if cells["is_current"] is not None and not isinstance(cells["is_current"], int):
            raise ValueError("a row's is_current is neither an integer nor NULL")
        for name in ("status", "source_url", "quoted_text", "metadata"):
            if not _is_str_or_none(cells[name]):
                raise ValueError(f"a row's {name} is neither text nor NULL")
        out.append(cells)
    return out


def read_row(db_path, node_id: str, use_owner: "bool | None" = None) -> "dict | None":
    """The raw row of `node_id` in the store at `db_path`, read through the shared owner-read helper only.

    Behind engramd.inspect_raw_reads_via_owner (default OFF) the read goes to the engramd owner when `db_path`
    is this home's store; the owner's answer replaces the db_path.exists() precondition. Flag ON and the owner
    down, refusing or answering malformed RAISES InspectRawOwnerReadError: never None, never a partial dict,
    never a direct fallback. Flag OFF opens the store `mode=ro`. None means the store answered zero rows.

    `use_owner`: None (default) reads the flag here, once; a caller that has already decided passes that
    decision (computed by `owner_read.flag_applies`, never any other way)."""
    with _reader(db_path, use_owner) as (conn, via_owner):
        rows = conn.execute(_ROW_SQL, (node_id,)).fetchall()
    return _checked(lambda answer: _checked_row(answer, node_id), rows, via_owner)


def read_audit_rows(db_path, use_owner: "bool | None" = None) -> list:
    """Every observation as a dict keyed by _AUDIT_COLUMNS, read the way read_row reads (same flag, same
    errors). The url, quote and metadata are NULL unless the evidence row's url is file://."""
    with _reader(db_path, use_owner, _NEVER_EMPTY_AUDIT) as (conn, via_owner):
        rows = conn.execute(_AUDIT_SQL).fetchall()
    return _checked(_checked_audit_rows, rows, via_owner, _NEVER_EMPTY_AUDIT)


def _checked(check, rows, use_owner: bool, never_empty: str = _NEVER_EMPTY_ROW):
    """`check(rows)`, its ValueError turned into the typed error (both statements)."""
    try:
        return check(rows)
    except ValueError as exc:
        spec = _owner_spec(never_empty)
        via = "the engramd owner answered" if use_owner else "the store answered"
        remedy = (f"retry once the owner is healthy, or set engramd.{spec.flag_key} to false to read "
                  "the store directly" if use_owner else "check the store")
        raise InspectRawOwnerReadError(
            f"{via} a row that does not match the node schema ({exc}); {remedy}. {spec.never_empty}"
        ) from exc


@contextlib.contextmanager
def _reader(db_path, use_owner: "bool | None", never_empty: str = _NEVER_EMPTY_ROW):
    """Yields (read connection, use_owner). Each caller sends its own statement by name, so the read-template
    scanner sees which one it is."""
    db_path = Path(db_path)
    spec = _owner_spec(never_empty)
    if use_owner is None:
        use_owner = owner_read.flag_applies(spec, db_path)
    if not use_owner:
        # Flag OFF: classify the store path before any open (#3960). Not found stays a FileNotFoundError (exit 1
        # in the CLI); a path that cannot be checked, or is not a regular file (a FIFO would block the open), is
        # "could not be read" (exit 3), with the helper's one-line message and a remedy that is never "create it".
        # Kept: it maps the unusable classes to InspectRawOwnerReadError (exit 3); open_reader's own check would
        # raise them unmapped.
        try:
            owner_read.check_store_path(db_path)
        except owner_read.StoreUnusable as exc:
            raise InspectRawOwnerReadError(str(exc)) from exc
    # Failures from the owner-read helper (owner down, a refusal, an unusable answer, a failed ping, a client
    # that will not load) propagate UNCHANGED: each already carries its own complete remedy, and some say the
    # flag will not help. Only the malformed-row message below is this function's own, so its wording depends
    # on use_owner (flag OFF names neither the owner nor the flag).
    if use_owner:
        owner_read.ping(spec)  # the owner's answer replaces the db_path.exists() precondition
    def _unreadable(exc: sqlite3.Error) -> InspectRawOwnerReadError:
        # Flag OFF only: the store exists but sqlite cannot read it as a store (not a database, a directory,
        # no `nodes` table). Not exit 1: that code means "node or store not found". Names neither the owner nor
        # the flag, like the malformed-row message below.
        return InspectRawOwnerReadError(
            f"the store at {db_path} could not be read ({exc}); check the store, or retry if another process "
            f"holds a lock on it. {spec.never_empty}"
        )

    try:
        conn = owner_read.open_reader(spec, db_path, use_owner)
    except sqlite3.Error as exc:
        if use_owner:
            raise
        raise _unreadable(exc) from exc
    try:
        try:
            yield conn, use_owner
        except sqlite3.Error as exc:
            if use_owner:
                raise
            raise _unreadable(exc) from exc
    finally:
        conn.close()


def _refuse_relative_home() -> None:
    try:
        owner_read.engram_home()  # a RELATIVE ENGRAM_HOME is refused here (alpha #3863), the one resolution for tools
    except ValueError as exc:
        print(f"ERROR: {' '.join(str(exc).split())}", file=sys.stderr)
        sys.exit(BAD_HOME_EXIT)


def _exit_read_failed(exc: Exception) -> None:
    # Empty stdout, one stderr line (the helper's own message, verbatim), a code of its own: never 1.
    print(f"ERROR: {type(exc).__name__}: {' '.join(str(exc).split())}", file=sys.stderr)
    sys.exit(OWNER_READ_FAILED_EXIT)


def _get_row(node_id: str) -> dict | None:
    # Two usage refusals, each by its own narrow check BEFORE the read, so no handler around the read has to
    # guess which of its ValueErrors it is looking at (a handler as wide as ValueError once reported a node id
    # sqlite could not encode as a relative home).
    _refuse_relative_home()
    try:
        node_id.encode("utf-8")  # a lone surrogate (a stray non-UTF-8 argv byte) cannot name a node: ids are UTF-8 text
    except UnicodeEncodeError:
        print(f"ERROR: node id is not valid UTF-8, so it cannot name a node: {node_id!r}", file=sys.stderr)
        sys.exit(BAD_ID_EXIT)
    try:
        return read_row(DB_PATH, node_id)
    except FileNotFoundError:
        print(f"ERROR: DB not found at {DB_PATH}", file=sys.stderr)
        print(f"  Set ENGRAM_HOME to point at your engram data directory.", file=sys.stderr)
        sys.exit(1)
    except InspectRawOwnerReadError as exc:
        _exit_read_failed(exc)


def _get_field_value(row: dict, field: str):
    """Extract a stripped field from the raw DB row."""
    if field in _TABLE_STRIPPED_COLS:
        raw = row.get(field)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    if field in _METADATA_STRIPPED_KEYS:
        meta_raw = row.get("metadata") or "{}"
        try:
            meta = json.loads(meta_raw)
        except (json.JSONDecodeError, TypeError):
            meta = {}
        return meta.get(field)

    if field == "parsed_metadata":
        meta_raw = row.get("metadata") or "{}"
        try:
            return json.loads(meta_raw)
        except (json.JSONDecodeError, TypeError):
            return {}

    raise ValueError(f"Unknown stripped field: {field!r}")


def _list_available(node_id: str, row: dict) -> None:
    """Print a summary of which stripped fields have non-null values for this node."""
    print(f"Node: {node_id}  (type={row.get('type', '?')})")
    print(f"DB: {DB_PATH}")
    print()
    print("Stripped field availability:")

    for field in sorted(ALL_STRIPPED_FIELDS):
        try:
            val = _get_field_value(row, field)
        except Exception as exc:
            print(f"  {field:22s}  ERROR: {exc}")
            continue

        if val is None:
            print(f"  {field:22s}  null (not set for this node)")
        elif field == "embedding":
            if isinstance(val, list):
                print(f"  {field:22s}  [{len(val)}-element float array]  first5={val[:5]}")
            else:
                print(f"  {field:22s}  {type(val).__name__} (unexpected shape)")
        elif field == "confidence_history":
            if isinstance(val, list):
                print(f"  {field:22s}  [{len(val)}-entry list]  latest={val[-1] if val else 'empty'}")
            else:
                print(f"  {field:22s}  {type(val).__name__} (unexpected shape)")
        elif field == "parsed_metadata":
            if isinstance(val, dict):
                keys = sorted(val.keys())
                print(f"  {field:22s}  dict with keys: {keys}")
            else:
                print(f"  {field:22s}  {type(val).__name__} (unexpected shape)")
        else:
            # content_hash, git_sha
            if val:
                short = str(val)[:20] + ("..." if len(str(val)) > 20 else "")
                print(f"  {field:22s}  {short!r}")
            else:
                print(f"  {field:22s}  empty string (set but empty)")

    print()
    print(f"Access a specific field: python inspect_raw.py {node_id} --field <name>")


# ---- the dead-evidence audit (#2474) ------------------------------------------------------------

_VERIFIES, _CANDIDATE, _UNRECOVERABLE = "verifies_at_pin", "candidate_only", "unrecoverable"
_R_BLOB = "quote found in the blob at the stored git_sha"
_R_HASH = "a file matching the stored content_hash holds the quote"
_R_NOPIN = "quote found in a file at a new path; no pin is stored"
_R_PINFAIL = "the pin did not verify; quote found only in today's file"
_R_NOFILE = "no file found"
_R_ABSENT = "quote absent"
_R_NOREV = "pinned revision not found in the repositories searched"
_R_NOQUOTE = "no quote stored"
_R_RELATIVE = "relative path"
_R_OFFHASH = "quote found in the blob at the stored git_sha, but its hash is not the stored content_hash"

_HEX_SHA = re.compile(r"[0-9a-fA-F]{4,64}")
_MIN_SHA_ALONE = 7  # with a stored content_hash the hash confirms the blob, so git's own minimum (4) is enough


class GitUnavailable(RuntimeError):
    """git cannot be run at all: every pin would read as not found, so the audit does not answer."""


def _is_regular_file(path: str, unreadable: set) -> bool:
    """A path that cannot even be checked (not merely absent) is added to `unreadable`."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError:
        unreadable.add(path)
        return False


class _Git:
    """The read-only git calls (rev-parse, cat-file), with the write path's executable. `errors` counts the
    calls that gave no answer at all (timeout, cannot spawn, killed); "no such object or repository" is an
    answer. No lazy fetch and no transport (a partial clone must not write into a searched repository), no
    replace refs (they would swap the content at the pin), and no inherited GIT_DIR and friends. A git that
    does not know GIT_NO_LAZY_FETCH still runs no transport, but may write the filter into a partial clone's
    config."""

    def __init__(self, exe: str):
        self.exe = exe
        self.errors = 0

    def _spawn(self, args: tuple) -> "subprocess.CompletedProcess":
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0",
                   GIT_ALLOW_PROTOCOL="none", GIT_TERMINAL_PROMPT="0")
        return subprocess.run([self.exe, *args], capture_output=True, env=env, timeout=60)

    def require(self) -> None:
        try:
            code = self._spawn(("--version",)).returncode
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise GitUnavailable(f"git ({self.exe}) cannot be run: {exc}") from exc
        if code != 0:
            raise GitUnavailable(f"git ({self.exe}) cannot be run: --version exited {code}")

    def run(self, *args: str) -> "bytes | None":
        """stdout of one git command, or None if it failed."""
        try:
            done = self._spawn(args)
        except ValueError:  # an argument no process can carry (a NUL byte): the path, not git
            return None
        except (OSError, subprocess.SubprocessError):
            self.errors += 1
            return None
        if done.returncode < 0:
            self.errors += 1
        return done.stdout if done.returncode == 0 else None

    def repo_of(self, directory: str) -> "tuple[str, str] | None":
        """(git dir, the repository's directory) for the repository holding `directory`, or None. Later calls
        name the git dir itself, so a core.worktree setting that points elsewhere cannot lose a pin."""
        out = self.run("-C", directory, "rev-parse", "--absolute-git-dir")
        if out is None:
            return None
        git_dir = os.fsdecode(out).rstrip("\n")
        out = self.run("-C", directory, "rev-parse", "--show-toplevel")  # fails in a bare repository
        top = os.fsdecode(out).rstrip("\n") if out else ""
        # A `.git` FILE in the work tree points at a separate git dir, whatever that directory is called.
        if os.path.basename(git_dir) == ".git" and not os.path.isfile(os.path.join(top, ".git") if top else ""):
            return git_dir, os.path.dirname(git_dir)
        return git_dir, top or git_dir


def _same_file(a: str, b: str) -> bool:
    """Whether two spellings name one file (a case-insensitive filesystem keeps the letter case typed)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _nearest_existing_dir(path: str) -> str:
    directory = os.path.dirname(path)
    while directory != os.path.dirname(directory):
        try:
            if os.path.isdir(directory):
                break
        except ValueError:
            pass
        directory = os.path.dirname(directory)
    return directory


def _parts(path: str) -> list:
    return [p for p in path.split("/") if p not in ("", ".")]


def _common_tail(a: list, b: list) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


class _Root:
    """One --search-root: the repository holding it, the repositories below it and its regular files, listed
    once. Symlinked files and directories are neither followed nor read."""

    def __init__(self, path: str, git: _Git, unreadable: set):
        self.path = path
        self.repos: list = []
        self.files: list = []  # (scope directory, path): the scope is the nearest repository, else the root
        self._hashes: "dict | None" = None
        scopes = {path: path}

        def _count(exc):
            unreadable.add(exc.filename or path)

        holding = git.repo_of(path)
        if holding:
            self.repos.append(holding)
        for directory, dirs, names in os.walk(path, onerror=_count):
            scope = scopes.get(directory) or scopes.get(os.path.dirname(directory), path)
            looks_bare = "HEAD" in names and "objects" in dirs and "refs" in dirs
            dot_git = ".git" in dirs or ".git" in names
            found = git.repo_of(directory) if dot_git or looks_bare else None
            # Bare only if git says THIS directory is the repository, not merely that it looks like one.
            bare = bool(looks_bare and found and _same_file(found[0], directory))
            if found and (dot_git or bare):
                self.repos.append(found)
                scope = directory
            scopes[directory] = scope
            dirs[:] = [] if bare else sorted(d for d in dirs if d != ".git")
            if bare:
                continue
            for name in sorted(names):
                full = os.path.join(directory, name)
                try:
                    if name != ".git" and stat.S_ISREG(os.lstat(full).st_mode):
                        self.files.append((scope, full))
                except OSError:
                    unreadable.add(full)

    def like(self, old_parts: list) -> list:
        """The files that look like the cited one: in each scope, those sharing the longest tail of the cited
        path (at least the file name). No fallback to a shorter tail when that file lacks the quote."""
        best: dict = {}
        for scope, full in self.files:
            n = _common_tail(_parts(os.path.relpath(full, scope)), old_parts)
            if not n:
                continue
            if n > best.get(scope, (0, []))[0]:
                best[scope] = (n, [full])
            elif n == best[scope][0]:
                best[scope][1].append(full)
        return sorted(f for _n, files in best.values() for f in files)

    def with_hash(self, digest: str, hash_of) -> list:
        if self._hashes is None:
            self._hashes = {}
            for _scope, full in self.files:
                self._hashes.setdefault(hash_of(full), []).append(full)
        return self._hashes.get(digest, [])


class _Audit:
    def __init__(self, maps: list, search_roots: list, match, normalise, git: _Git):
        self.maps = maps
        self.git = git
        self.unreadable: set = set()
        self.roots = [_Root(r, git, self.unreadable) for r in search_roots]
        self._match, self._normalise = match, normalise
        self._repo_at: dict = {}
        self._commits: dict = {}
        self._hashes: dict = {}

    def _bytes(self, path: str) -> "bytes | None":
        if not _is_regular_file(path, self.unreadable):
            return None
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            self.unreadable.add(path)
            return None

    def _hash_of(self, path: str) -> "str | None":
        if path not in self._hashes:
            data = self._bytes(path)
            self._hashes[path] = None if data is None else hashlib.sha256(data).hexdigest()
        return self._hashes[path]

    def _quote_in(self, data: "bytes | None", quote: str, filename: str) -> "str | None":
        if data is None:
            return None
        # The write path reads with Path.read_text: utf-8 with replacement and universal newlines.
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        return self._match(quote, text, filename)

    def _repo_near(self, path: str) -> "tuple[str, str] | None":
        directory = _nearest_existing_dir(path)
        if directory not in self._repo_at:
            self._repo_at[directory] = self.git.repo_of(directory)
        return self._repo_at[directory]

    def _commit(self, repo: str, sha: str) -> "str | None":
        """The full id of the commit `sha` names in the git dir `repo`. A ref spelled like it is not the pin."""
        if (repo, sha) not in self._commits:
            out = self.git.run(f"--git-dir={repo}", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
            oid = out.decode("ascii", "replace").strip() if out else ""
            self._commits[(repo, sha)] = oid if oid.startswith(sha.lower()) else None
        return self._commits[(repo, sha)]

    def _longest_at(self, repo: str, oid: str, paths: list) -> list:
        """The longest suffix (or suffixes of equal length) of any of `paths` that is a blob at the commit."""
        all_parts = [_parts(p) for p in paths]
        for length in range(max(len(p) for p in all_parts), 0, -1):
            found = []
            for parts in all_parts:
                if len(parts) < length or ".." in parts[-length:]:
                    continue
                rel = "/".join(parts[-length:])
                kind = self.git.run(f"--git-dir={repo}", "cat-file", "-t", f"{oid}:{rel}")
                if rel not in found and kind is not None and kind.strip() == b"blob":
                    found.append(rel)
            if found:
                return found
        return []

    def classify(self, old: str, quote: "str | None", git_sha: str, content_hash: str) -> dict:
        row = {"class": _UNRECOVERABLE, "reason": None, "found_path": None, "found_repo": None,
               "git_sha": None, "content_hash": None, "match": None}

        def done(cls, reason, **extra):
            row.update({"class": cls, "reason": reason}, **extra)
            return row

        if not os.path.isabs(old):
            return done(_UNRECOVERABLE, _R_RELATIVE)
        if quote is None or not self._normalise(quote):
            return done(_UNRECOVERABLE, _R_NOQUOTE)

        digest = content_hash.lower()
        long_enough = len(git_sha) >= (4 if digest else _MIN_SHA_ALONE)
        sha = git_sha if long_enough and _HEX_SHA.fullmatch(git_sha) else ""
        mapped = []
        for src, dst in self.maps:
            target = _mapped(old, src, dst)
            if target is not None:
                mapped.append(target)
        old_parts = _parts(old)
        seen_repos: set = set()
        state = {"commit": False, "read": False, "off_hash": None}

        def blob_hit(found) -> bool:
            if not sha or found is None or found[0] in seen_repos:
                return False
            seen_repos.add(found[0])
            repo, where = found
            oid = self._commit(repo, sha)
            if oid is None:
                return False
            state["commit"] = True
            for rel in self._longest_at(repo, oid, [old, *mapped]):
                data = self.git.run(f"--git-dir={repo}", "cat-file", "blob", f"{oid}:{rel}")
                state["read"] = state["read"] or data is not None
                how = self._quote_in(data, quote, rel)
                # A stored content_hash names the pinned file: another blob reached by a suffix of the path
                # is not the pin, whatever it says.
                if not how:
                    continue
                hit = {"found_repo": where, "found_path": rel, "git_sha": git_sha, "match": how}
                if not digest or hashlib.sha256(data).hexdigest() == digest:
                    done(_VERIFIES, _R_BLOB, **hit)
                    return True
                state["off_hash"] = state["off_hash"] or hit  # not the pin; reported if no real pin is found
            return False

        def hash_hit(path: str) -> bool:
            if not digest or self._hash_of(path) != digest:
                return False
            how = self._quote_in(self._bytes(path), quote, path)
            state["read"] = True
            if how:
                done(_VERIFIES, _R_HASH, found_path=path, content_hash=content_hash, match=how)
            return bool(how)

        # Every place is searched for a pin hit before anything settles on candidate_only.
        for path in mapped:
            if blob_hit(self._repo_near(path)) or hash_hit(path):
                return row
        if blob_hit(self._repo_near(old)):
            return row
        for root in self.roots:
            if any(blob_hit(repo) for repo in root.repos):
                return row
            if digest and any(hash_hit(path) for path in root.with_hash(digest, self._hash_of)):
                return row

        if state["off_hash"]:
            return done(_CANDIDATE, _R_OFFHASH, **state["off_hash"])

        candidates = list(mapped)
        for root in self.roots:
            candidates.extend(root.like(old_parts))
        for path in candidates:
            data = self._bytes(path)
            if data is None:
                continue
            state["read"] = True
            how = self._quote_in(data, quote, path)
            if how:
                return done(_CANDIDATE, _R_PINFAIL if (git_sha or content_hash) else _R_NOPIN,
                            found_path=path, match=how)
        if sha and not state["commit"]:
            return done(_UNRECOVERABLE, _R_NOREV)
        return done(_UNRECOVERABLE, _R_ABSENT if state["read"] else _R_NOFILE)


def _mapped(old: str, src: str, dst: str) -> "str | None":
    """`old` rewritten by the --map src=dst, or None if src is not a whole-component prefix of it."""
    prefix = src.rstrip("/")
    if old != src and not old.startswith(prefix + "/"):
        return None
    return os.path.abspath(dst.rstrip("/") + old[len(prefix):])


def audit_evidence(rows: list, maps: list, search_roots: list) -> dict:
    """The audit's report over `rows` (read_audit_rows). Reads files and git objects; writes nothing. Raises
    GitUnavailable when git cannot be run."""
    # Import notices are held back so that "git cannot be run" stays one stderr line.
    notices = io.StringIO()
    try:
        with contextlib.redirect_stderr(notices):
            observation = owner_read.import_runtime("engram_observation")
            core = owner_read.import_runtime("engram_core")
    except BaseException:
        sys.stderr.write(notices.getvalue())  # they may say why the import failed
        raise
    git = _Git(core.GIT_EXE)
    git.require()
    sys.stderr.write(notices.getvalue())
    audit = _Audit(maps, search_roots, observation._match_quote_in_content,
                   observation._normalize_for_equivalence, git)
    matched = [0] * len(maps)
    counts = {_VERIFIES: 0, _CANDIDATE: 0, _UNRECOVERABLE: 0}
    with_file, dead = 0, []
    for node in rows:
        url = node["source_url"]
        if url is None:
            continue
        with_file += 1
        old = url[len("file://"):]
        if os.path.isabs(old) and _is_regular_file(old, audit.unreadable):
            continue
        for i, (src, dst) in enumerate(maps):
            matched[i] += _mapped(old, src, dst) is not None
        meta = core._metadata_dict(node["metadata"])
        git_sha, content_hash = (v if isinstance(v, str) else "" for v in (meta.get("git_sha"),
                                                                           meta.get("content_hash")))
        result = audit.classify(old, node["quoted_text"], git_sha, content_hash)
        counts[result["class"]] += 1
        dead.append({"id": node["id"], "status": node["status"], "is_current": node["is_current"],
                     "class": result.pop("class"), "reason": result.pop("reason"), "old_path": old, **result})
    note = None
    if not maps and not search_roots:
        note = ("no --search-root or --map was given: a relocated repository or file reads as unrecoverable, "
                "which does not mean the source is lost")
    return {
        "population": {"observations": len(rows), "with_file_evidence": with_file, "dead": len(dead), **counts},
        "search_roots": list(search_roots),
        "maps": [{"old": o, "new": n, "matched": m} for (o, n), m in zip(maps, matched)],
        "note": note,
        "unreadable_paths": len(audit.unreadable),
        "git_errors": git.errors,
        "rows": dead,
    }


def _run_audit(maps: list, search_roots: list) -> None:
    _refuse_relative_home()
    try:
        rows = read_audit_rows(DB_PATH)
    except (FileNotFoundError, InspectRawOwnerReadError) as exc:
        _exit_read_failed(exc)  # a missing store is "could not be read" here: the audit has no "not found"
    try:
        report = audit_evidence(rows, maps, search_roots)
    except GitUnavailable as exc:
        _exit_read_failed(exc)
    print(json.dumps(report, indent=2))


def _map_arg(value: str) -> tuple:
    old, sep, new = value.partition("=")
    if not sep or not old or not new:
        raise argparse.ArgumentTypeError(f"expected OLD=NEW, got {value!r}")
    return old, new


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Raw access to ENGRAM fields stripped from agent-facing MCP returns.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("node_id", nargs="?", help="Node ID to inspect (e.g. ob_NNNN, dv_NNNN)")
    parser.add_argument(
        "--field", "-f",
        choices=sorted(ALL_STRIPPED_FIELDS),
        metavar="FIELD",
        help=f"Stripped field to retrieve. One of: {', '.join(sorted(ALL_STRIPPED_FIELDS))}",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output as JSON (useful for piping). Default: human-readable.",
    )
    parser.add_argument("--audit-evidence", action="store_true",
                        help="Read-only audit of observations whose file:// evidence is gone (JSON output).")
    parser.add_argument("--map", action="append", default=[], type=_map_arg, metavar="OLD=NEW",
                        help="With --audit-evidence: also look for a cited path with prefix OLD under NEW.")
    parser.add_argument("--search-root", action="append", default=[], metavar="DIR",
                        help="With --audit-evidence: also search the repositories and files under DIR.")
    args = parser.parse_args()

    if args.audit_evidence:
        if args.node_id is not None or args.field is not None:
            parser.error("--audit-evidence takes no node_id and no --field")
        for root in args.search_root:
            if not os.path.isdir(root):
                parser.error(f"--search-root is not a directory: {root}")
        _run_audit(args.map, [os.path.abspath(r) for r in args.search_root])
        return
    if args.map or args.search_root:
        parser.error("--map and --search-root need --audit-evidence")
    if args.node_id is None:
        parser.error("the following arguments are required: node_id")

    row = _get_row(args.node_id)
    if row is None:
        print(f"ERROR: Node '{args.node_id}' not found in {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    if args.field is None:
        _list_available(args.node_id, row)
        return

    try:
        val = _get_field_value(row, args.field)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if val is None:
        if args.as_json:
            print("null")
        else:
            print(f"Field '{args.field}' is null (not set for node {args.node_id})")
        return

    if args.as_json:
        print(json.dumps(val, indent=2))
    else:
        # Human-readable output
        if args.field == "embedding":
            if isinstance(val, list):
                print(f"embedding for {args.node_id}: [{len(val)}-element float array]")
                print(f"  first5:  {val[:5]}")
                print(f"  last5:   {val[-5:]}")
                print(f"  min={min(val):.6f}  max={max(val):.6f}")
            else:
                print(repr(val))
        elif args.field == "confidence_history":
            if isinstance(val, list):
                print(f"confidence_history for {args.node_id}: [{len(val)} entries]")
                for i, entry in enumerate(val):
                    print(f"  [{i}] {entry}")
            else:
                print(repr(val))
        elif args.field == "parsed_metadata":
            print(f"parsed_metadata for {args.node_id}:")
            print(json.dumps(val, indent=2))
        else:
            print(f"{args.field} for {args.node_id}: {val!r}")


if __name__ == "__main__":
    main()
