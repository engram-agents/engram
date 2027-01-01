"""Pure-Python ENGRAM backup dump + index rebuild — zero sqlite3-CLI dependency.

This is the single reusable backup mechanism shared by every #720 call site
(server `_commit_snapshot`, `tools/engram-fix-git-backup.sh`,
`tools/engram-regenerate-embeddings.py`). It deliberately uses only the
stdlib `sqlite3` module — never the `sqlite3` command-line binary — because
that binary is NOT guaranteed installed (verified absent on real installs),
and shelling out to it under `except: pass` silently skips the backup on
those hosts (the class-5 failure mode #720 itself was meant to prevent).

The dump excludes ALL regenerable/derived data so git diffs stay small and
grow linearly instead of churning a fresh multi-MB blob every nap:

  - embedding values  — nulled (regenerable from claim text via the embed model)
  - nodes_fts*         — the FTS5 index + its shadow tables + the fts5vocab
                         table (rebuildable from the restored rows)
  - vec_nodes          — the sqlite-vec KNN index, if the extension is loaded
                         (install-conditional: absent when sqlite-vec didn't load)

It also leaves out the ROWS (not the table) of ``ROWS_NOT_DUMPED_TABLES``: the engramd owner's write ledger (#5298),
so a store restored from the dump has an empty ledger.

Restore contract (all three regenerable layers rebuilt, none shipped):
  1. sqlite3 new.db < knowledge.sql          # base rows; embedding NULL; no FTS/vec
  2. backfill embeddings (needs the embed model — lives in the regen tool)
  3. rebuild_fts_index(db)                    # rebuild + exclude retracted AND superseded rows (#727, #2746)
  4. vec backfill (server _backfill_vec_nodes at first _get_db, if ext loads)

Verified round-trip (2026-06-03, Ariadne): base-table parity exact, embeddings
NULL+regenerable, FTS search returns byte-identical hit counts post-rebuild,
no sqlite3 CLI anywhere. The fts5vocab table must be dropped BEFORE its parent
nodes_fts or `iterdump` itself raises `no such fts5 table: main.nodes_fts`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from engram_regular_io import write_regular_bytes_synced

# First line of every dump: a SQL comment (every reader that runs the dump skips it) that says WHEN the dump was
# taken. The restore drill reads it to tell a difference made after the dump from one that is not.
DUMP_MARKER_PREFIX = "-- engram-dumped-at: "
# The marker's time is the moment the dump's content was TRUE of the live graph: the capture time. Exactly the
# format ``format_dump_time`` writes; ``dump_stripped(dumped_at=...)`` refuses anything else (a newline in it
# would inject a statement line into the dump).
_DUMP_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


def format_dump_time(epoch: "float | None" = None) -> str:
    """The marker time format (UTC ISO, microseconds, trailing Z) for ``epoch`` seconds, or for now."""
    t = datetime.now(timezone.utc) if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _without_marker(data: bytes) -> bytes:
    """``data`` minus its first line when that line is the dump marker (only the first line is the marker)."""
    if data.startswith(DUMP_MARKER_PREFIX.encode("ascii")):
        nl = data.find(b"\n")
        return b"" if nl < 0 else data[nl + 1:]
    return data


def dump_matches_committed(new_path, old) -> bool:
    """True when the dump at ``new_path`` equals ``old`` EXCLUDING the marker line on either side.

    ``old`` is the committed dump: its bytes (``bytes``) or the path of a file (anything else). If nothing but the
    marker differs, the old content is still true from the old marker time on, so a commit path keeps the OLD file
    (old marker included) instead of committing a one-line diff. A missing file or a ``None`` ``old`` is "changed"
    (False): the caller then commits as before. Never raises."""
    try:
        if old is None:
            return False
        old_bytes = bytes(old) if isinstance(old, (bytes, bytearray)) else open(old, "rb").read()
        with open(new_path, "rb") as f:
            return _without_marker(f.read()) == _without_marker(old_bytes)
    except (OSError, TypeError, ValueError):
        return False


_KEEP_CHUNK = 1024 * 1024


def _same_dump_without_marker(new_path, committed: bytes) -> bool:
    """True when the file at ``new_path`` equals ``committed`` EXCLUDING the marker line on either side. Streams the
    file in chunks and compares against a ``memoryview`` of ``committed``: no second copy of the dump is built, and
    the dump is never read into one ``str`` (#5017 memory contract)."""
    marker = DUMP_MARKER_PREFIX.encode("ascii")
    view = memoryview(committed)
    if committed.startswith(marker):
        nl = committed.find(b"\n")
        view = view[len(committed) if nl < 0 else nl + 1:]
    pos = 0
    with open(new_path, "rb") as f:
        chunk = f.readline()
        if chunk.startswith(marker):
            chunk = f.read(_KEEP_CHUNK)
        while chunk:
            if view[pos:pos + len(chunk)] != chunk:
                return False
            pos += len(chunk)
            chunk = f.read(_KEEP_CHUNK)
    return pos == len(view)


def keep_committed_dump_if_unchanged(git, sql_path, name: str = "knowledge.sql") -> bool:
    """The one skip-unchanged step both commit paths use. When the fresh dump at ``sql_path`` differs from the dump
    committed at HEAD by the marker line only, rewrite the local file with the committed bytes (old marker, exact
    bytes) and return True; the split of that file is deterministic, so the parts then equal HEAD's and the
    caller's ``git status`` shows nothing to commit. The committed dump is read with ``read_committed_dump`` in
    whichever layout HEAD has (the split directory or the old single file), in the repo that holds ``sql_path``.
    In every other case, including any git failure or a damaged committed dump, return False and leave the fresh
    dump in place. Never raises: "unchanged" is an optimisation, a failed check must fall back to committing.

    ``git`` and ``name`` are kept for the callers' sake (both pass the runner of their own repo); the repo is the
    directory of ``sql_path``."""
    try:
        repo_dir = os.path.dirname(os.path.abspath(str(sql_path)))
        committed = read_committed_dump("HEAD", repo_dir=repo_dir)
        if committed is None or not _same_dump_without_marker(sql_path, committed):
            return False
        mode = stat.S_IMODE(os.stat(sql_path).st_mode)
        tmp = f"{sql_path}.keep.{os.getpid()}.tmp"
        try:
            write_regular_bytes_synced(tmp, committed)
            os.chmod(tmp, mode)
            os.replace(tmp, sql_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception:  # noqa: BLE001 - see the docstring
        return False


# --------------------------------------------------------------------------------------------------------------
# Split dump (#5017): the single dump file as a directory of statement-aligned parts, and back.
# --------------------------------------------------------------------------------------------------------------

SPLIT_DIR_NAME = "knowledge.sql.d"
SPLIT_MANIFEST_NAME = "MANIFEST.json"
SPLIT_CAP_BYTES = 40 * 1024 * 1024  # under GitHub's 50 MiB warning, far under its 100 MiB refusal
_SPLIT_TMP_MAX_AGE_S = 10 * 60  # a younger temp dir may belong to a live concurrent split
_PART_NAME_RE = re.compile(r"^[0-9]{4}-[A-Za-z0-9_-]+\.sql\Z")
_CREATE_TABLE_RE = re.compile(
    r"""^CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"""
    r"""("(?:[^"]|"")+"|\[[^\]]+\]|`(?:[^`]|``)+`|'(?:[^']|'')+'|[^\s(]+)""",
    re.IGNORECASE,
)
_TAIL_START_RE = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+INDEX|INDEX|TRIGGER|VIEW|TEMP\s+TRIGGER|TEMP\s+VIEW)\b", re.IGNORECASE
)


class DumpSplitError(RuntimeError):
    """The dump cannot be split safely; nothing was written."""


class DumpJoinError(RuntimeError):
    """The split dump is damaged or inconsistent; the message names the part."""


_SPLIT_READ_CHUNK = 1 << 20


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _statement_body(stmt: str) -> str:
    """``stmt`` without its leading blank and ``--`` comment lines (the marker rides on the first statement)."""
    lines = stmt.split("\n")
    i = 0
    while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith("--")):
        i += 1
    return "\n".join(lines[i:]).lstrip()


def _unquote_ident(token: str) -> str:
    if len(token) >= 2 and token[0] in "\"'`" and token[-1] == token[0]:
        return token[1:-1].replace(token[0] * 2, token[0])
    if len(token) >= 2 and token[0] == "[" and token[-1] == "]":
        return token[1:-1]
    return token


def _label_safe(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", label)


def _statements_from_lines(lines):
    """Yield the dump's statements as ``(text, raw)``: the exact text (newlines kept) from the end of the previous
    one, and the same statement's original UTF-8 bytes. ``lines`` is an iterable of ``(line_text, line_bytes)``
    (each line ending in "\\n" except possibly the last). Lines accumulate until ``sqlite3.complete_statement``
    says the statement is whole, so a cut never lands inside a multi-line statement or a quoted value. A remainder
    that never completes raises. The caller keeps the bytes (1 byte per ASCII character whatever else the dump
    holds) and drops the text once the statement's boundary and label are decided."""
    acc: list = []
    raws: list = []
    for line, raw in lines:
        acc.append(line)
        raws.append(raw)
        joined = "".join(acc)
        if sqlite3.complete_statement(joined):
            yield joined, b"".join(raws)
            acc = []
            raws = []
    if acc:
        raise DumpSplitError(
            "dump ends in an incomplete statement (no closing ';'): %r" % ("".join(acc)[:80],)
        )


def _split_prefixes(out_dir: str) -> tuple:
    """The sibling prefixes of ``out_dir``'s split: ``(.<name>.tmp-, .<name>.old-)``."""
    base = os.path.basename(out_dir)
    return f".{base}.tmp-", f".{base}.old-"


def _real_sibling_dirs(parent: str, prefix: str) -> list:
    """The real directories (never a symlink) in ``parent`` whose names start with ``prefix``."""
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return []
    found = []
    for entry in entries:
        try:
            if entry.name.startswith(prefix) and not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                found.append(entry)
        except OSError:
            continue
    return found


def _recover_interrupted_swap(parent: str, out_dir: str) -> None:
    """If ``out_dir`` is missing, a crash may have come between the swap's two renames, leaving the only copy of
    the old parts in ``.<name>.old-*``. Exactly one such directory: rename it back. More than one: raise, naming
    them (never guess which is the good one). Runs before any cleanup, and does nothing when ``out_dir`` exists."""
    if os.path.lexists(out_dir):
        return
    olds = _real_sibling_dirs(parent, _split_prefixes(out_dir)[1])
    if len(olds) == 1:
        os.rename(olds[0].path, out_dir)
    elif len(olds) > 1:
        names = ", ".join(sorted(e.name for e in olds))
        raise DumpSplitError(
            f"{os.path.basename(out_dir)} is missing and several old copies are left beside it ({names}); "
            "not guessing which one to restore, nothing was removed"
        )


def _rmtree_split_dir(path: str, ignore_errors: bool = False) -> None:
    """``shutil.rmtree`` of a split directory this module made, after giving its owner rwx back: a directory
    without owner write (an earlier build gave a read-only dump's directory 0555) keeps its entries, so a plain
    rmtree fails and the copy leaks. Callers pass real directories only; a symlink is never followed."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IRWXU)
    except OSError:
        if not ignore_errors:
            raise
    shutil.rmtree(path, ignore_errors=ignore_errors)


def _remove_stale_split_siblings(parent: str, out_dir: str) -> None:
    """Remove leftovers of an interrupted split of ``out_dir``: ``.<name>.old-*`` (only called while ``out_dir``
    exists) and ``.<name>.tmp-*`` older than ten minutes (a younger one may belong to a live concurrent split).
    Only these two prefixes, only real directories (a symlink is never followed and never removed through)."""
    tmp_prefix, old_prefix = _split_prefixes(out_dir)
    now = time.time()
    for entry in _real_sibling_dirs(parent, tmp_prefix) + _real_sibling_dirs(parent, old_prefix):
        try:
            if entry.name.startswith(tmp_prefix) and now - entry.stat(follow_symlinks=False).st_mtime < _SPLIT_TMP_MAX_AGE_S:
                continue
            _rmtree_split_dir(entry.path)
        except OSError as exc:
            print(f"[engram backup] could not remove stale split dir {entry.path}: {exc}", file=sys.stderr)


def _check_rev(rev) -> None:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise ValueError(f"invalid git rev {rev!r}")


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def split_dump(sql_path, out_dir, cap_bytes: int = SPLIT_CAP_BYTES) -> dict:
    """Split the dump file at ``sql_path`` into statement-aligned parts under ``out_dir`` plus ``MANIFEST.json``.

    Cuts only between statements. A new part starts at each ``CREATE TABLE`` (label: the table), at the first
    index / trigger / view after the tables (label ``tail``), and when the next statement would take the part past
    ``cap_bytes`` (label ``<label>-2``, ``-3``, ...). Statements before the first table go to ``head``. Part files
    are ``<seq:04d>-<label>.sql``. A single statement over ``cap_bytes``, or a dump ending mid-statement, raises
    ``DumpSplitError`` and writes nothing.

    The parts are built in a temp directory beside ``out_dir`` and checked: joined in manifest order they must
    equal the input file byte for byte (sha256 and length). Only then is ``out_dir`` swapped in (old one renamed
    aside, new one renamed in, old one removed). Any failure before the final rename leaves ``out_dir`` as it was
    and removes the temp. Deterministic. Returns ``{parts, bytes, sha256, largest_part}``."""
    if not isinstance(cap_bytes, int) or cap_bytes <= 0:
        raise DumpSplitError("cap_bytes must be a positive integer")
    out_dir = os.path.abspath(str(out_dir))
    parent = os.path.dirname(out_dir)
    os.makedirs(parent, exist_ok=True)
    if os.path.lexists(out_dir) and (os.path.islink(out_dir) or not os.path.isdir(out_dir)):
        raise DumpSplitError(f"{out_dir} exists and is not a real directory; refusing to replace it")
    # Recovery first, cleanup second: after a crash between the swap's two renames the only copy of the old parts
    # is in .old-*, and it must be back in place before anything is deleted.
    _recover_interrupted_swap(parent, out_dir)
    _remove_stale_split_siblings(parent, out_dir)

    # Never more exposed than the source dump: parts and manifest take its permission bits; the directory takes
    # an existing out_dir's mode, else the dump's with each read bit's execute bit added. The owner always keeps
    # rwx on the directory: without owner write a re-split cannot remove the swapped-out old directory, and every
    # run would leave a full copy behind (a read-only dump, 0444, gave 0555). Only owner bits change, so no
    # wider exposure.
    file_mode = stat.S_IMODE(os.stat(sql_path).st_mode)
    if os.path.isdir(out_dir):
        dir_mode = stat.S_IMODE(os.stat(out_dir).st_mode)
    else:
        dir_mode = file_mode | ((file_mode & 0o444) >> 2)
    dir_mode |= stat.S_IRWXU

    tmp_prefix, old_prefix = _split_prefixes(out_dir)
    tmp = tempfile.mkdtemp(prefix=tmp_prefix, dir=parent)
    swapped = False
    try:
        entries: list = []
        largest = 0

        def write_part(label: str, stmts: list) -> None:
            nonlocal largest
            name = f"{len(entries):04d}-{_label_safe(label)}.sql"
            data = b"".join(stmts)  # statements are kept as their original UTF-8 bytes, never as a wide str
            path = os.path.join(tmp, name)
            # One regular file, never through a link, fsynced (#4380 ratchet: no plain truncating open).
            write_regular_bytes_synced(path, data)
            os.chmod(path, file_mode)
            entries.append({"name": name, "bytes": len(data), "sha256": _sha256(data)})
            largest = max(largest, len(data))

        # Parts are written as soon as they are complete; only the open part is held, never the whole dump twice.
        base_label = "head"
        k = 1
        tables_seen = False
        tail_started = False
        cur_label = "head"
        cur_stmts: list = []
        cur_size = 0
        # The input is streamed line by line (a "\n" never falls inside a multi-byte character, so decoding per
        # line is exact), hashed and counted as it goes: the whole file is never held, in bytes or in text. Each
        # line is decoded only to find statement boundaries; a part is accumulated as raw bytes, because a str is
        # as wide per character as its widest character (one emoji makes a whole decoded part 4 bytes/char).
        in_hash = hashlib.sha256()
        want_len = 0
        dumped_at = None

        def lines():
            nonlocal want_len, dumped_at
            with open(sql_path, "rb") as src:
                for n, raw in enumerate(src):
                    in_hash.update(raw)
                    want_len += len(raw)
                    try:
                        line = raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise DumpSplitError(f"dump is not valid UTF-8: {exc}") from exc
                    if "\0" in line:
                        raise DumpSplitError("dump contains a NUL character")
                    if n == 0 and line.startswith(DUMP_MARKER_PREFIX):
                        dumped_at = line[len(DUMP_MARKER_PREFIX):].split("\n", 1)[0].rstrip("\r")
                    yield line, raw

        for stmt, raw_stmt in _statements_from_lines(lines()):
            size = len(raw_stmt)
            body = _statement_body(stmt)
            del stmt  # the decoded text is done with: only the label rules below need ``body``
            m = _CREATE_TABLE_RE.match(body)
            if m:
                tables_seen = True
                tail_started = False
                base_label, k = _unquote_ident(m.group(1)), 1
                if cur_stmts:
                    write_part(cur_label, cur_stmts)
                    cur_stmts, cur_size = [], 0
                cur_label = base_label
            elif tables_seen and not tail_started and _TAIL_START_RE.match(body):
                tail_started = True
                base_label, k = "tail", 1
                if cur_stmts:
                    write_part(cur_label, cur_stmts)
                    cur_stmts, cur_size = [], 0
                cur_label = "tail"
            if size > cap_bytes:
                raise DumpSplitError(
                    f"a single statement in part {base_label!r} is {size} bytes, over the {cap_bytes}-byte cap; "
                    "it cannot be split"
                )
            if cur_stmts and cur_size + size > cap_bytes:
                write_part(cur_label, cur_stmts)
                cur_stmts, cur_size = [], 0
                k += 1
                cur_label = f"{base_label}-{k}"
            del body
            cur_stmts.append(raw_stmt)
            cur_size += size
        if cur_stmts:
            write_part(cur_label, cur_stmts)
        del cur_stmts
        if want_len == 0:
            raise DumpSplitError("dump is empty")
        want_sha = in_hash.hexdigest()

        # The invariant, checked on what is on disk and streamed back in chunks: the parts in manifest order
        # hash and count to the input's sha256 and length.
        overall = hashlib.sha256()
        total = 0
        for e in entries:
            with open(os.path.join(tmp, e["name"]), "rb") as rf:
                while True:
                    chunk = rf.read(_SPLIT_READ_CHUNK)
                    if not chunk:
                        break
                    overall.update(chunk)
                    total += len(chunk)
        if total != want_len or overall.hexdigest() != want_sha:
            raise DumpSplitError("split invariant failed: the joined parts differ from the input dump")
        manifest = {
            "format": 1,
            "dumped_at": dumped_at,
            "cap_bytes": cap_bytes,
            "parts": entries,
            "bytes": total,
            "sha256": want_sha,
        }
        manifest_path = os.path.join(tmp, SPLIT_MANIFEST_NAME)
        write_regular_bytes_synced(  # LAST
            manifest_path,
            (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode("utf-8"),
        )
        os.chmod(manifest_path, file_mode)
        os.chmod(tmp, dir_mode)
        _fsync_dir(tmp)

        old = None
        if os.path.lexists(out_dir):
            old = os.path.join(parent, old_prefix + os.urandom(6).hex())
            os.rename(out_dir, old)
        try:
            os.rename(tmp, out_dir)
        except BaseException:
            if old is not None:
                os.rename(old, out_dir)  # put the old parts back
            raise
        swapped = True
        _fsync_dir(parent)
        if old is not None:
            _rmtree_split_dir(old, ignore_errors=True)
    finally:
        if not swapped:
            _rmtree_split_dir(tmp, ignore_errors=True)
    return {"parts": len(entries), "bytes": total, "sha256": manifest["sha256"], "largest_part": largest}


def _manifest_part_names(manifest_bytes: "bytes | None", where: str):
    """The parsed manifest and its part names in order, after the checks every reader applies: present, valid
    JSON, format 1, a non-empty ``parts`` list of valid, unique, ascending names. Raises ``DumpJoinError``."""
    if manifest_bytes is None:
        raise DumpJoinError(f"{SPLIT_MANIFEST_NAME} is missing in {where}")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DumpJoinError(f"{SPLIT_MANIFEST_NAME} in {where} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise DumpJoinError(
            f"{SPLIT_MANIFEST_NAME} in {where} has unsupported format "
            f"{manifest.get('format') if isinstance(manifest, dict) else None!r} (expected 1)"
        )
    entries = manifest.get("parts")
    if not isinstance(entries, list) or not entries:
        raise DumpJoinError(f"{SPLIT_MANIFEST_NAME} in {where} lists no parts")
    names: list = []
    prev = None
    for e in entries:
        name = e.get("name") if isinstance(e, dict) else None
        if not isinstance(name, str) or not _PART_NAME_RE.match(name):
            raise DumpJoinError(f"{SPLIT_MANIFEST_NAME} in {where} lists an invalid part name: {name!r}")
        if name in names:
            raise DumpJoinError(f"part {name} is listed twice in {SPLIT_MANIFEST_NAME} in {where}")
        if prev is not None and name <= prev:
            raise DumpJoinError(
                f"part {name} is out of order in {SPLIT_MANIFEST_NAME} in {where} (after {prev})"
            )
        names.append(name)
        prev = name
    return manifest, names


def _join_and_check(manifest_bytes: "bytes | None", read_part, listed_sql: "list | None", where: str) -> bytes:
    """Shared by the directory and git joins. ``read_part(name)`` returns a part's bytes or None when absent;
    ``listed_sql`` is every ``*.sql`` name actually present beside the manifest. Raises ``DumpJoinError``
    naming the part (or the manifest) on any inconsistency; returns the joined bytes."""
    manifest, names = _manifest_part_names(manifest_bytes, where)
    entries = manifest["parts"]
    chunks = []
    overall = hashlib.sha256()
    total = 0
    for e in entries:
        name = e["name"]
        data = read_part(name)
        if data is None:
            raise DumpJoinError(f"part {name} is missing in {where}")
        if len(data) != e.get("bytes"):
            raise DumpJoinError(f"part {name} in {where} has {len(data)} bytes, manifest says {e.get('bytes')}")
        if _sha256(data) != e.get("sha256"):
            raise DumpJoinError(f"part {name} in {where} differs from the manifest (sha256 mismatch)")
        overall.update(data)
        total += len(data)
        chunks.append(data)
        del data
    if listed_sql is not None:
        extra = sorted(n for n in listed_sql if n not in set(names))
        if extra:
            raise DumpJoinError(f"extra part not in the manifest in {where}: {', '.join(extra)}")
    if total != manifest.get("bytes") or overall.hexdigest() != manifest.get("sha256"):
        raise DumpJoinError(f"joined parts in {where} differ from the manifest's total (parts: {', '.join(names)})")
    # Checked while reading, so the join is the last step: the chunks are released the moment it is built (one
    # extra full copy only for the instant of the join itself; a single part is returned as it is).
    if len(chunks) == 1:
        return chunks[0]
    joined = b"".join(chunks)
    chunks.clear()
    return joined


def join_dump(dir_path) -> bytes:
    """The joined bytes of the split dump in ``dir_path``, checked against its ``MANIFEST.json``. Raises
    ``DumpJoinError`` (naming the part) on a missing / unparseable / wrong-format manifest, a missing part, a part
    whose size or sha256 differs, an extra ``*.sql`` the manifest does not list, or a joined total that differs."""
    d = str(dir_path)

    def read_part(name):
        try:
            with open(os.path.join(d, name), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    try:
        with open(os.path.join(d, SPLIT_MANIFEST_NAME), "rb") as f:
            manifest_bytes = f.read()
    except FileNotFoundError:
        manifest_bytes = None
    try:
        present = [n for n in os.listdir(d) if n.endswith(".sql")]
    except OSError as exc:
        raise DumpJoinError(f"cannot list {d}: {exc}") from exc
    return _join_and_check(manifest_bytes, read_part, present, d)


def _git_bytes_runner(repo_dir: str):
    def run(*args: str):
        return subprocess.run(["git", "-C", repo_dir, *args], capture_output=True)
    return run


def _git_text_runner(repo_dir: str):
    def run(*args: str):
        return subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True)
    return run


def join_dump_from_git(git, rev: str, path: str = SPLIT_DIR_NAME, *, repo_dir: str, git_bytes=None) -> bytes:
    """The joined bytes of the split dump stored at ``<rev>:<path>/``, with the same checks as ``join_dump``.

    Signature (the one choice the contract left open): ``git`` is the caller's text-mode runner (like
    ``engram_core._git``), used for ``ls-tree`` names; part blobs must be compared as BYTES, so they are read with
    ``git cat-file blob`` through ``git_bytes`` (a ``git(*args)`` callable returning a CompletedProcess with
    ``bytes`` stdout) when given, else through ``subprocess`` run as ``git -C <repo_dir>``. ``repo_dir`` is a
    required keyword, so the fallback never depends on a cwd."""
    _check_rev(rev)
    run_bytes = git_bytes if git_bytes is not None else _git_bytes_runner(str(repo_dir))
    where = f"{rev}:{path}"

    listing = git("ls-tree", "--name-only", "-z", rev, f"{path}/")
    if listing.returncode != 0:
        raise DumpJoinError(f"git ls-tree failed for {where}: {str(listing.stderr).strip()}")
    present = [n.rsplit("/", 1)[-1] for n in str(listing.stdout).split("\0") if n]
    in_tree = set(present)

    def blob(name):
        """The blob's bytes; None when ``name`` is not in the tree; any other git failure raises."""
        if name not in in_tree:
            return None
        r = run_bytes("cat-file", "blob", f"{rev}:{path}/{name}")
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else str(r.stderr or "")
            first = (err.strip().splitlines() or ["no error text"])[0]
            raise DumpJoinError(f"git could not read part {name}: {first}")
        return r.stdout

    return _join_and_check(blob(SPLIT_MANIFEST_NAME), blob, [n for n in present if n.endswith(".sql")], where)


def read_committed_dump(rev: str = "HEAD", *, repo_dir) -> "bytes | None":
    """The dump committed at ``rev`` in the git repo at ``repo_dir``, whichever layout it has: the split directory
    (joined and checked) if ``knowledge.sql.d/MANIFEST.json`` is there, else the old single ``knowledge.sql``
    blob, else ``None``. Never guesses: a git failure other than "path not in the tree" raises ``RuntimeError``."""
    _check_rev(rev)
    repo_dir = str(repo_dir)
    git = _git_text_runner(repo_dir)
    git_b = _git_bytes_runner(repo_dir)

    def has(path: str) -> bool:
        r = git("ls-tree", "--name-only", rev, "--", path)
        if r.returncode != 0:
            raise RuntimeError(f"git ls-tree {rev} -- {path} failed: {r.stderr.strip()}")
        return bool(r.stdout.strip())

    if has(f"{SPLIT_DIR_NAME}/{SPLIT_MANIFEST_NAME}"):
        return join_dump_from_git(git, rev, SPLIT_DIR_NAME, repo_dir=repo_dir, git_bytes=git_b)
    if has("knowledge.sql"):
        r = git_b("cat-file", "blob", f"{rev}:knowledge.sql")
        if r.returncode != 0:
            raise RuntimeError(
                f"git cat-file {rev}:knowledge.sql failed: {r.stderr.decode('utf-8', 'replace').strip()}"
            )
        return r.stdout
    return None


def split_parts_not_in_index(repo_dir=None, path: str = SPLIT_DIR_NAME, *, git=None) -> list:
    """What a commit of the index would lack of the split dump: ``[MANIFEST.json]`` when the manifest is not
    staged, else every part the STAGED manifest lists that is not staged, in manifest order. ``[]`` means the index
    holds a complete split. ``git add -A -- <dir>`` skips files an ignore rule matches inside the directory without
    an error (a ``*.sql`` rule stages the manifest and no part), so a caller checks this after the add and before
    it untracks the single ``knowledge.sql``. ``git`` is the caller's text-mode runner (like ``engram_core._git``,
    the one its own add went through); without it, git runs as ``git -C <repo_dir>``. Raises ``DumpJoinError`` on a
    staged manifest that does not parse, ``RuntimeError`` on a git failure."""
    if git is None:
        git = _git_text_runner(str(repo_dir))
    listing = git("ls-files", "-z", "--", f"{path}/")
    if listing.returncode != 0:
        raise RuntimeError(f"git ls-files -- {path}/ failed: {str(listing.stderr).strip()}")
    staged = {n.rsplit("/", 1)[-1] for n in str(listing.stdout).split("\0") if n}
    if SPLIT_MANIFEST_NAME not in staged:
        return [SPLIT_MANIFEST_NAME]
    r = git("cat-file", "blob", f":{path}/{SPLIT_MANIFEST_NAME}")
    if r.returncode != 0:
        raise RuntimeError(f"git cat-file :{path}/{SPLIT_MANIFEST_NAME} failed: {str(r.stderr).strip()}")
    # The manifest is ASCII JSON (split_dump writes it with json.dumps), so the text runner reads it exactly.
    _, names = _manifest_part_names(str(r.stdout).encode("utf-8"), f"the index ({path})")
    return [n for n in names if n not in staged]


def split_parts_ignored(repo_dir, dir_path, path: str = SPLIT_DIR_NAME) -> list:
    """The files of the split dump in ``dir_path`` (its ``MANIFEST.json`` and every part it lists) that an ignore
    rule of the repo at ``repo_dir`` matches, so ``git add`` of the directory into an empty index would skip them.
    Checked with ``--no-index``: for a caller about to stage into a fresh repository, as engram-fix-git-backup.sh
    is before it removes the old history. ``[]`` means none is ignored. Raises ``DumpJoinError`` on a manifest that
    does not parse, ``RuntimeError`` on a git failure (including ``repo_dir`` not being a repository)."""
    d = str(dir_path)
    try:
        with open(os.path.join(d, SPLIT_MANIFEST_NAME), "rb") as f:
            manifest_bytes = f.read()
    except FileNotFoundError:
        manifest_bytes = None
    _, names = _manifest_part_names(manifest_bytes, d)
    rel = [f"{path}/{n}" for n in (SPLIT_MANIFEST_NAME, *names)]
    r = subprocess.run(["git", "-C", str(repo_dir), "check-ignore", "--no-index", "-z", "--stdin"],
                       input="\0".join(rel) + "\0", capture_output=True, text=True)
    if r.returncode == 1:
        return []
    if r.returncode == 0:
        return [p.rsplit("/", 1)[-1] for p in r.stdout.split("\0") if p]
    raise RuntimeError(f"git check-ignore failed (exit {r.returncode}): {r.stderr.strip()}")


LAYOUT_COMMIT_SUBJECT = "backup: split knowledge.sql into knowledge.sql.d (layout only, content unchanged)"
_SINGLE_DUMP_NAME = "knowledge.sql"
_GITIGNORE_LINE = b"/knowledge.sql"


def rev_tracks_single_dump(git, rev: str = "HEAD") -> bool:
    """True when the commit ``rev`` tracks the single ``knowledge.sql`` and not the split directory's manifest: the
    layout every install had before #5017, and the one the layout-only commit (#5039) leaves. A repository with no
    commit yet is False. ``git`` is the caller's text-mode runner (like ``engram_core._git``). Raises
    ``RuntimeError`` when git cannot answer, so a caller never takes "cannot tell" for "already split"."""
    _check_rev(rev)
    r = git("ls-tree", "--name-only", "-z", rev, "--", _SINGLE_DUMP_NAME, f"{SPLIT_DIR_NAME}/{SPLIT_MANIFEST_NAME}")
    if r.returncode != 0:
        if rev == "HEAD":
            v = git("rev-parse", "-q", "--verify", "HEAD")
            if v.returncode == 1 and not str(v.stderr or "").strip():
                return False  # an unborn branch: nothing is tracked yet
        raise RuntimeError(f"git ls-tree {rev} failed: {str(r.stderr).strip()}")
    names = {n for n in str(r.stdout).split("\0") if n}
    return _SINGLE_DUMP_NAME in names and f"{SPLIT_DIR_NAME}/{SPLIT_MANIFEST_NAME}" not in names


def build_layout_commit(git, repo_dir, parent: str, *, tmp_parent=None) -> dict:
    """Make the layout-only commit of the split transition (#5039) on top of ``parent`` and return it, WITHOUT moving
    any ref, the index or the working tree. ``parent`` (a commit sha) tracks the single ``knowledge.sql``; the new
    commit's tree is the parent's with ``knowledge.sql`` replaced by ``knowledge.sql.d/`` (the parts and manifest of
    THAT committed dump, never of a fresh one) and ``/knowledge.sql`` added to ``.gitignore`` (the parent's blob plus
    the line). Joined in manifest order the parts equal the parent's file byte for byte; the message says so and
    names the sha256 and length of the joined bytes.

    Built with plumbing only (``hash-object -w``, ``mktree``, ``commit-tree``), all through the caller's ``git``
    runner (text mode; it must accept ``input=``); the parts are written into a private temp directory (under
    ``tmp_parent`` when given) that is always removed. Before it returns ok the new commit is read back:
    ``join_dump_from_git`` must equal the parent's bytes, and the diff against the parent may touch only
    ``.gitignore``, ``knowledge.sql`` and ``knowledge.sql.d/*``. A part an ignore rule matches refuses (the commit
    would hold files ``git add`` skips). Never raises: ``{"ok": False, "reason": ...}``, with nothing moved (loose
    objects may remain; they are harmless). On success ``{"ok": True, "made": True, "sha", "sha256", "bytes",
    "parts"}``; a temp-directory removal that fails adds ``cleanup_warning`` and is not fatal."""
    res: dict = {"ok": False, "made": False, "reason": "", "sha": None}
    tmp = None

    def fail(msg: str) -> dict:
        res["reason"] = msg
        return res

    def run(what: str, *args, **kw):
        r = git(*args, **kw)
        if r.returncode != 0:
            raise RuntimeError(f"git {what} failed: {str(r.stderr).strip()}")
        return str(r.stdout)

    try:
        _check_rev(parent)
        repo_dir = str(repo_dir)
        committed = read_committed_dump(parent, repo_dir=repo_dir)
        if committed is None:
            return fail(f"{parent[:12]} has no dump to split")
        if tmp_parent:
            os.makedirs(str(tmp_parent), mode=0o700, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="layout-", dir=str(tmp_parent) if tmp_parent else None)
        src = os.path.join(tmp, _SINGLE_DUMP_NAME)
        write_regular_bytes_synced(src, committed)
        out_dir = os.path.join(tmp, SPLIT_DIR_NAME)
        split_dump(src, out_dir)
        os.unlink(src)
        names = sorted(os.listdir(out_dir))
        if SPLIT_MANIFEST_NAME not in names:
            return fail("the split of the committed dump has no manifest")

        rel = [f"{SPLIT_DIR_NAME}/{n}" for n in names]
        ig = git("check-ignore", "--no-index", "-z", "--stdin", input="\0".join(rel) + "\0")
        if ig.returncode == 0:
            hit = [p.rsplit("/", 1)[-1] for p in str(ig.stdout).split("\0") if p]
            return fail("refused: an ignore rule matches " + ", ".join(hit)
                        + " (check .gitignore for a rule such as *.sql); knowledge.sql left tracked")
        if ig.returncode != 1:
            return fail(f"git check-ignore failed: {str(ig.stderr).strip()}")

        sub = []
        for n in names:
            sha = run(f"hash-object {n}", "hash-object", "-w", "--no-filters", "--", os.path.join(out_dir, n)).strip()
            if not sha:
                return fail(f"git hash-object gave no id for {n}")
            sub.append(f"100644 blob {sha}\t{n}\n")
        sub_tree = run("mktree (knowledge.sql.d)", "mktree", input="".join(sub)).strip()

        root, gi_entry = [], None
        for rec in run("ls-tree", "ls-tree", "-z", parent).split("\0"):
            if not rec:
                continue
            meta, _, name = rec.partition("\t")
            if name in (_SINGLE_DUMP_NAME, SPLIT_DIR_NAME):
                continue
            if name == ".gitignore":
                gi_entry = meta.split()
                continue
            root.append(f"{rec}\0")
        old_gi = b""
        if gi_entry is not None:
            if len(gi_entry) != 3 or gi_entry[1] != "blob" or gi_entry[0] not in ("100644", "100755"):
                return fail(f".gitignore at {parent[:12]} is not a regular file")
            r = _git_bytes_runner(repo_dir)("cat-file", "blob", f"{parent}:.gitignore")
            if r.returncode != 0:
                return fail(f"cannot read .gitignore at {parent[:12]}")
            old_gi = r.stdout
        if gi_entry is not None and _GITIGNORE_LINE in [ln.strip() for ln in old_gi.splitlines()]:
            gi_mode, gi_sha = gi_entry[0], gi_entry[2]
        else:
            body = old_gi + (b"\n" if old_gi and not old_gi.endswith(b"\n") else b"") + _GITIGNORE_LINE + b"\n"
            gi_path = os.path.join(tmp, "gitignore")
            write_regular_bytes_synced(gi_path, body)
            gi_mode = gi_entry[0] if gi_entry else "100644"
            gi_sha = run("hash-object .gitignore", "hash-object", "-w", "--no-filters", "--", gi_path).strip()
        root.append(f"{gi_mode} blob {gi_sha}\t.gitignore\0")
        root.append(f"040000 tree {sub_tree}\t{SPLIT_DIR_NAME}\0")
        new_tree = run("mktree (root)", "mktree", "-z", input="".join(root)).strip()

        joined_sha, total = _sha256(committed), len(committed)
        subject = LAYOUT_COMMIT_SUBJECT
        detail = (f"The {len(names) - 1} parts of knowledge.sql.d, joined in manifest order, are byte for byte the\n"
                  f"knowledge.sql of the parent commit {parent}. This commit changes where the\n"
                  f"dump is stored, not what it says; the next commit carries the content as per-part diffs.\n\n"
                  f"joined sha256: {joined_sha}\njoined length: {total} bytes\nparts: {len(names) - 1}\n"
                  f"parent: {parent}\n")
        new = run("commit-tree", "commit-tree", new_tree, "-p", parent, "-m", subject, "-m", detail).strip()
        if not new:
            return fail("git commit-tree gave no id")

        # Read it back before anyone moves a ref onto it.
        joined = join_dump_from_git(git, new, repo_dir=repo_dir)
        if joined != committed:
            return fail("verification failed: the parts do not join to the parent's knowledge.sql")
        del joined
        changed = [p for p in run("diff-tree", "diff-tree", "-r", "--no-renames", "--name-only", "-z", parent, new).split("\0") if p]
        stray = [p for p in changed if p not in (".gitignore", _SINGLE_DUMP_NAME) and not p.startswith(f"{SPLIT_DIR_NAME}/")]
        if stray:
            return fail("verification failed: the commit touches " + ", ".join(stray))
        if run("ls-tree", "ls-tree", "--name-only", new, "--", _SINGLE_DUMP_NAME).strip():
            return fail("verification failed: knowledge.sql is still tracked in the layout commit")
        res.update(ok=True, made=True, sha=new, sha256=joined_sha, bytes=total, parts=len(names) - 1, reason="")
        return res
    except Exception as e:  # noqa: BLE001 - every failure is the caller's to report; nothing has moved
        return fail(f"{type(e).__name__}: {e}")
    finally:
        if tmp is not None:
            try:
                shutil.rmtree(tmp)
            except OSError as e:
                res["cleanup_warning"] = f"could not remove {tmp}: {e}"
                print(f"[engram backup] could not remove layout temp dir {tmp}: {e}", file=sys.stderr)


class BackupCapabilityError(RuntimeError):
    """This interpreter cannot make a verified SQL backup."""


def _load_stdlib_iterdump():
    """Return CPython's installed private ``_iterdump`` helper.

    Some supported SQLite bindings expose ``Connection.backup`` but not
    ``Connection.iterdump``. The bounded fallback is the helper installed
    with *this* interpreter, measured on CPython 3.12. It is intentionally
    loaded from this exact stdlib path rather than imported through the active
    ``sqlite3`` module: an embedding process may have aliased that module to a
    different binding. This is a private CPython API, not a version promise;
    unavailable, unloadable, or incompatible helpers refuse the backup.
    """
    try:
        helper_path = Path(sysconfig.get_path("stdlib")) / "sqlite3" / "dump.py"
        spec = importlib.util.spec_from_file_location("_engram_stdlib_sqlite3_dump", helper_path)
        if spec is None or spec.loader is None:
            raise ImportError("no loader")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        helper = getattr(module, "_iterdump", None)
    except Exception as exc:
        raise BackupCapabilityError(
            "SQL backup capability unavailable: could not load CPython stdlib "
            "sqlite3/dump.py (%s: %s)" % (type(exc).__name__, exc)
        ) from exc
    if not callable(helper):
        raise BackupCapabilityError(
            "SQL backup capability unavailable: CPython stdlib sqlite3/dump.py "
            "does not provide callable _iterdump"
        )
    return helper


def _select_dump_iterator(connection):
    """Return ``(iterator_factory, kind)`` for one already-open connection.

    Native ``iterdump`` is preferred. The fallback is selected only when it
    is genuinely absent/non-callable; once a choice is made, generation or
    restore failure is not retried through another iterator.
    """
    try:
        native = getattr(connection, "iterdump")
    except AttributeError:
        native = None
    except Exception as exc:
        raise BackupCapabilityError(
            "SQL backup capability unavailable: could not inspect native "
            "Connection.iterdump (%s: %s)" % (type(exc).__name__, exc)
        ) from exc
    if callable(native):
        return native, "native"
    helper = _load_stdlib_iterdump()
    return lambda: helper(connection), "stdlib-helper"



# Tables whose contents are derived/regenerable and must never reach the dump.
# nodes_fts* matches the FTS5 virtual table, its shadow tables
# (nodes_fts_data/idx/docsize/config) and the fts5vocab table (nodes_fts_vocab).
_DERIVED_TABLE_PREFIXES = ("nodes_fts",)
_DERIVED_TABLE_NAMES = ("vec_nodes",)

# Tables whose CREATE TABLE is dumped and whose rows are not. ``engramd_ledger.LEDGER_TABLE`` (a test ties them):
# its rows are request records that can hold node ids, and git would keep them past the ledger's retention window.
ROWS_NOT_DUMPED_TABLES = ("owner_write_ledger",)


# Canonical nodes_fts column list — SINGLE SOURCE OF TRUTH (#2077).
#
# Before this fix, the column list was hand-written in TWO places that
# drifted apart: engram_core.py's CREATE VIRTUAL TABLE nodes_fts carried all
# five columns (added by #403 to cover feeling_report's reported_state /
# trigger_text fields), while this module's rebuild_fts_index still had the
# original three. Two independent consequences followed:
#   1. rebuild_fts_index's delete-insert only touched 3 columns, so a
#      retracted node stayed FTS-findable through reported_state/trigger_text.
#   2. On restore, the dump strips nodes_fts and rebuild_fts_index recreated
#      it with 3 columns; engram_core's `CREATE TABLE IF NOT EXISTS` then
#      no-ops forever, leaving the graph permanently under-indexed.
#
# engram_core.py's CREATE VIRTUAL TABLE statement and every INSERT /
# delete-insert in this module now derive their column list from this one
# tuple. engram_backup.py is intentionally the home for it (not
# engram_core.py): it is the leaner, stdlib-only module several call sites
# (engram-regenerate-embeddings.py, the server's own restore path) already
# import without pulling in engram_core's full dependency chain.
#
# #1952 PR2 (engram-alpha#1817 / #1875): reported_state dropped, recall_summary
# + recall_keywords added. reported_state is now redundant with the untruncated
# claim (#1875 removes claim's 80-char cap for feeling_report nodes) plus
# recall_summary — indexing it separately just duplicates content in the FTS
# table. The column itself is NOT dropped from `nodes` (deliberately
# conservative scoping, see #1952 PR2's PR description) — only removed from
# the FTS column set. recall_summary/recall_keywords participate in FTS so a
# curated summary/keyword set actually affects retrieval (#1817 — before this
# they were write-only/display-only fields with zero effect on search hits).
# See PRAGMA user_version rung 4 in engram_core.py for the paired migration.
NODES_FTS_COLUMNS: tuple = (
    "claim",
    "quoted_text",
    "interpretation",
    "trigger_text",
    "recall_summary",
    "recall_keywords",
)


def _derived_drop_plan(conn: sqlite3.Connection) -> tuple[list[str], list[str], list[str]]:
    """Return (fts_triggers, vocab_tables, base_virtual_tables) to drop, in safe order.

    Order matters: fts5vocab tables depend on their parent FTS table, so they
    must be dropped first or `iterdump()` chokes trying to read the orphan.
    """
    triggers = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND sql LIKE '%nodes_fts%'"
        ).fetchall()
    ]
    vocab = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE sql LIKE '%fts5vocab%'"
        ).fetchall()
    ]
    # Parent virtual tables (nodes_fts + vec_nodes); dropping nodes_fts also
    # removes its shadow tables. Exclude the vocab tables already handled above.
    base = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND "
            "(name='nodes_fts' OR name='vec_nodes')"
        ).fetchall()
    ]
    return triggers, vocab, base


def _verify_dump_restores(sql_path: str, expected_nodes: "int | None") -> "int | None":
    """Restore the SQL dump at ``sql_path`` into ``:memory:`` and, when
    ``expected_nodes`` is not None, require the restored ``nodes`` count to
    match it. Raises ``RuntimeError`` on a count mismatch (and lets the
    ``sqlite3.Error`` from a dump that does not load propagate). Returns the
    restored node count (None when the snapshot has no ``nodes`` table).

    The dump must also end in a committed state: a dump cut before its final
    ``COMMIT;`` loads and counts fine, but a real restore rolls the open
    transaction back and the DB comes back empty. So after loading, the
    connection must not be in a transaction, and the last two non-empty lines
    must be ``COMMIT;`` then ``PRAGMA user_version = N;`` (the shape
    ``dump_stripped`` writes); otherwise ``RuntimeError``."""
    with open(sql_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    tail = [ln.strip() for ln in text.splitlines() if ln.strip()][-2:]
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(text)
        if mem.in_transaction:
            raise RuntimeError("dump verification failed: dump leaves a transaction open (no final COMMIT)")
        if (
            len(tail) != 2
            or tail[0] != "COMMIT;"
            or not re.fullmatch(r"PRAGMA user_version = \d+;", tail[1])
        ):
            raise RuntimeError(
                "dump verification failed: dump does not end in COMMIT; then PRAGMA user_version"
            )
        if expected_nodes is None:
            return None
        got = mem.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    finally:
        mem.close()
    if got != expected_nodes:
        raise RuntimeError(
            f"dump verification failed: restored {got} nodes, snapshot had {expected_nodes}"
        )
    return got


def dump_stripped(src_db_path: str, out_sql_path: str, dumped_at: "str | None" = None) -> dict:
    """Write a regenerable-stripped SQL text dump of ``src_db_path`` to ``out_sql_path``.

    Pure-Python: takes a consistent hot backup via the sqlite3 module's
    ``Connection.backup`` (never locks the live DB hard, WAL-safe), strips the
    derived data on the COPY only (the source DB is never modified), then writes
    a restorable ``iterdump`` to ``out_sql_path``.

    The write is atomic (#3951): the dump goes to a temp file beside
    ``out_sql_path``, is fsynced, is verified (it must restore into ``:memory:``
    with the same ``nodes`` count as the stripped snapshot), takes the existing
    target's permission bits, and only then replaces ``out_sql_path``. On any
    failure the temp is removed, the previous ``out_sql_path`` is left
    byte-identical (or absent), and the error is raised.

    The first line of the dump is the comment ``-- engram-dumped-at: <UTC ISO time>``
    (``DUMP_MARKER_PREFIX``): the moment the dump's content was true of the live graph. By default that is now,
    read before the hot backup. A caller that dumps a CAPTURED copy later than it captured it (the snapshot
    worker) passes ``dumped_at`` (``format_dump_time`` format) with the capture time; anything else raises
    ``ValueError`` before anything is written.

    The temp copy (``.engram-bk-*.snap.db``) holds the whole graph, so it stays beside its source: the data
    directory is its private place, never the shared system temp dir (#4957). Nothing of it survives any exit
    path: the copy is switched out of WAL right after the backup (``journal_mode=DELETE``, checked, and a
    different answer raises), its connection is closed, and then the main file and any ``-wal`` / ``-shm`` /
    ``-journal`` sidecar are unlinked, on success and on every failure.

    Returns a stats dict: ``{statements, bytes, fts_excluded, vec_excluded,
    verified_nodes, dumped_at}``.
    Raises on failure — callers MUST surface errors, never ``except: pass`` them
    (silent skip is the failure mode this module exists to eliminate).
    """
    # The dump time is read BEFORE the hot backup, so it is never later than the data it stamps: a change made
    # between this read and the backup is in the dump AND stamped after it, which only makes a later drill
    # more lenient, never wrongly strict.
    if dumped_at is None:
        dumped_at = format_dump_time()
    elif not isinstance(dumped_at, str) or not _DUMP_TIME_RE.match(dumped_at):
        raise ValueError("dumped_at must be a UTC time like 2026-01-02T03:04:05.123456Z (see format_dump_time)")
    src = sqlite3.connect(src_db_path)
    fd, snap = tempfile.mkstemp(
        suffix=".snap.db", dir=os.path.dirname(os.path.abspath(src_db_path)), prefix=".engram-bk-"
    )
    os.close(fd)  # nothing between mkstemp and here can raise; the fd never leaks
    bk = None
    try:
        bk = sqlite3.connect(snap)
        try:
            src.backup(bk)  # consistent hot backup, pure-Python, no CLI
        finally:
            src.close()

        # The backup copies the source's header, so a WAL source makes the copy WAL too, and a WAL copy
        # leaves -wal/-shm sidecars that unlinking the main file does not remove (#4957). Switch it out
        # of WAL now, and refuse to go on if SQLite says otherwise.
        mode_row = bk.execute("PRAGMA journal_mode=DELETE").fetchone()
        if not mode_row or str(mode_row[0]).lower() != "delete":
            raise RuntimeError(
                f"backup copy journal_mode is {mode_row[0] if mode_row else None!r} after PRAGMA "
                "journal_mode=DELETE, expected 'delete'; refusing to leave WAL sidecars behind"
            )

        triggers, vocab, base = _derived_drop_plan(bk)
        fts_excluded = any(t == "nodes_fts" for t in base) or bool(vocab)
        vec_excluded = any(t == "vec_nodes" for t in base)

        # Strip on the snapshot only — live DB untouched.
        bk.execute("UPDATE nodes SET embedding=NULL")

        # Load sqlite-vec into the snapshot connection so the vec0 virtual table
        # (vec_nodes) can be dropped — dropping a vec0 vtable requires its module.
        # Best-effort: if the extension is unavailable the DB won't have a vec_nodes
        # table to drop anyway. Do NOT swallow a drop failure into a silent no-op —
        # loud failure is the whole point of this module (#720).
        try:
            import sqlite_vec
            bk.enable_load_extension(True)
            sqlite_vec.load(bk)
            bk.enable_load_extension(False)
        except Exception:
            pass  # extension unavailable; if vec_nodes exists the drop below will raise (acceptable: pathological install)

        for tn in triggers:
            bk.execute(f"DROP TRIGGER IF EXISTS {tn}")
        for vn in vocab:  # vocab depends on parent FTS table → drop first
            bk.execute(f"DROP TABLE IF EXISTS {vn}")
        for tn in base:   # nodes_fts (+shadow) / vec_nodes
            bk.execute(f"DROP TABLE IF EXISTS {tn}")
        for name in ROWS_NOT_DUMPED_TABLES:  # on the snapshot only; an older store may not have the table
            if bk.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
                bk.execute(f"DELETE FROM {name}")
        bk.commit()

        # Read user_version BEFORE closing the snapshot — iterdump() does not
        # emit PRAGMA user_version, so restored DBs would land at 0 and
        # re-fire one-shot migrations (e.g. #274) even on an already-migrated
        # graph.  We append the PRAGMA explicitly so restore reproduces the
        # source's migration state (#781).
        src_user_version = bk.execute("PRAGMA user_version").fetchone()[0]

        # Count the stripped snapshot's nodes so the written dump can be
        # checked against it (a dump with no `nodes` table verifies by load only).
        has_nodes = bk.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
        ).fetchone()
        expected_nodes = (
            bk.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] if has_nodes else None
        )

        # Resolve capability before creating a SQL temp file. A backend with
        # neither native iterdump nor the bounded stdlib helper must leave the
        # destination wholly untouched.
        dump_iterator, iterator_kind = _select_dump_iterator(bk)

        # Atomic write (#3951): dump to a temp file beside the target, verify it
        # restores, and only then replace the target. A failure at any point
        # leaves the previous out_sql_path untouched and no temp behind.
        out_dir = os.path.dirname(os.path.abspath(out_sql_path))
        tfd, tmp_sql = tempfile.mkstemp(
            suffix=".sql.tmp", dir=out_dir, prefix=".engram-sql-"
        )
        try:
            # Wrap the fd FIRST: from here a raise anywhere closes it (the
            # `with` below), and the has_autoinc query no longer runs while the
            # raw fd is unowned. If fdopen itself fails the fd is still ours.
            try:
                out_f = os.fdopen(tfd, "w", encoding="utf-8")
            except BaseException:
                os.close(tfd)
                raise
            # Dropping the derived tables can leave sqlite_sequence present but
            # with no AUTOINCREMENT table left to recreate it on restore;
            # iterdump still emits `DELETE FROM "sqlite_sequence"`, which then
            # fails to load ("no such table"). Skip that one statement then.
            has_autoinc = bk.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND sql LIKE '%AUTOINCREMENT%'"
            ).fetchone()
            statements = 0
            with out_f as f:
                f.write(DUMP_MARKER_PREFIX + dumped_at + "\n")  # a comment, not a statement: not counted
                try:
                    lines = dump_iterator()
                    if iterator_kind == "stdlib-helper":
                        lines = iter(lines)
                    for line in lines:
                        if not has_autoinc and line.startswith('DELETE FROM "sqlite_sequence"'):
                            continue
                        f.write(line + "\n")
                        statements += 1
                except TypeError as exc:
                    if iterator_kind != "stdlib-helper":
                        raise
                    raise BackupCapabilityError(
                        "SQL backup capability unavailable: CPython stdlib sqlite3/dump.py "
                        "_iterdump is incompatible with this connection (%s: %s)"
                        % (type(exc).__name__, exc)
                    ) from exc
                # Append user_version after the COMMIT so it executes on restore.
                f.write(f"PRAGMA user_version = {src_user_version};\n")
                statements += 1
                f.flush()
                os.fsync(f.fileno())
            verified_nodes = _verify_dump_restores(tmp_sql, expected_nodes)
            # mkstemp creates 0600; in a directory with a default POSIX ACL that
            # sets the ACL mask to `---` and nulls inherited named-user entries.
            # Give the temp the old target's mode bits (chmod re-derives the mask).
            try:
                mode = stat.S_IMODE(os.stat(out_sql_path).st_mode)
            except FileNotFoundError:
                mode = 0o644
            os.chmod(tmp_sql, mode)
            os.replace(tmp_sql, out_sql_path)
        except BaseException:
            try:
                os.unlink(tmp_sql)
            except OSError:
                pass
            raise
        bk.close()
    finally:
        # Close first, THEN unlink: the connection's own sidecars go with it, and a leftover one is
        # removed below. "Already gone" is silent; any other failure is reported on stderr and NEVER
        # raised: cleanup must not turn a finished dump into an error, nor replace the original
        # exception of a failed one (#4957).
        if bk is not None:
            try:
                bk.close()
            except sqlite3.Error as exc:
                print(f"[engram backup] could not close the temp copy {snap}: {exc}", file=sys.stderr)
        for sfx in ("", "-wal", "-shm", "-journal"):
            try:
                os.unlink(snap + sfx)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(f"[engram backup] could not remove temp file {snap + sfx}: {exc}", file=sys.stderr)

    return {
        "statements": statements,
        "bytes": os.path.getsize(out_sql_path),
        "fts_excluded": fts_excluded,
        "vec_excluded": vec_excluded,
        "verified_nodes": verified_nodes,
        "dumped_at": dumped_at,
        "iterator_kind": iterator_kind,
    }


def probe_sql_backup_capability() -> dict:
    """Exercise this interpreter's actual SQL backup path on a scratch DB.

    The result describes this running interpreter and backend only. It is not
    cached or persisted: health and install callers need a real round-trip,
    not a backend-name or method-presence guess.
    """
    result = {
        "available": False,
        "error": None,
        "backend_sqlite_version": getattr(sqlite3, "sqlite_version", None),
        "python_version": ".".join(str(p) for p in sys.version_info[:3]),
        "interpreter": sys.executable,
        "iterator_kind": None,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="engram-sql-backup-probe-") as directory:
            source = os.path.join(directory, "probe.db")
            dump = os.path.join(directory, "probe.sql")
            conn = sqlite3.connect(source)
            try:
                conn.execute("CREATE TABLE nodes(id TEXT PRIMARY KEY, claim TEXT, embedding BLOB)")
                conn.execute(
                    "INSERT INTO nodes(id, claim, embedding) VALUES (?, ?, ?)",
                    ("ob_backup_probe", "SQL backup capability probe", b"probe-embedding"),
                )
                conn.execute("PRAGMA user_version = 4888")
                conn.commit()
            finally:
                conn.close()

            stats = dump_stripped(source, dump)
            result["iterator_kind"] = stats.get("iterator_kind")
            restored = sqlite3.connect(":memory:")
            try:
                with open(dump, "r", encoding="utf-8") as fh:
                    restored.executescript(fh.read())
                row = restored.execute(
                    "SELECT id, claim, embedding FROM nodes WHERE id = ?", ("ob_backup_probe",)
                ).fetchone()
                if row != ("ob_backup_probe", "SQL backup capability probe", None):
                    raise RuntimeError("restored probe row or stripped embedding did not match")
                if restored.execute("PRAGMA user_version").fetchone()[0] != 4888:
                    raise RuntimeError("restored probe user_version did not match")
            finally:
                restored.close()
    except Exception as exc:
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
        return result
    result["available"] = True
    return result



def _existing_fts_columns(conn: sqlite3.Connection) -> list | None:
    """Return the visible column names of an existing ``nodes_fts`` table, in
    declared order, or None if the table doesn't exist.

    PRAGMA table_info works on FTS5 virtual tables and reports exactly the
    columns declared in the ``fts5(...)`` clause (excluding the content=/
    content_rowid= key=value config, which aren't columns) — a more reliable
    read than parsing the stored CREATE VIRTUAL TABLE SQL text by hand.
    """
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes_fts'"
    ).fetchone()
    if not has_table:
        return None
    return [row[1] for row in conn.execute("PRAGMA table_info(nodes_fts)").fetchall()]


def check_fts_integrity(conn: sqlite3.Connection, probe_k: int | None = None,
                        time_limit_s: float | None = None) -> dict:
    """Probe ``nodes_fts`` for ranking-path corruption and report a distinct,
    structured result -- never a silent pass (engram-alpha#2678, forum #398).

    ``nodes_fts`` is an external-content FTS5 table (``content='nodes'``):
    the index stores only tokens/positions, and ranking a match (``ORDER BY
    rank``, which invokes ``bm25()``) reads auxiliary data to score it. If
    that auxiliary data has drifted out of sync for a given term's postings
    (SQLite's own ``SQLITE_CORRUPT_VTAB``), ranking raises "database disk
    image is malformed" for THAT TERM while ``PRAGMA quick_check`` still
    reports "ok", plain ``MATCH`` (no ``ORDER BY rank``) still succeeds, and
    every OTHER term ranks fine -- so the desync is invisible to every check
    ENGRAM already runs and silent until a real query happens to rank the
    one bad term. See Consumers below for what goes dark before that day.

    DESIGN HISTORY -- read before changing the vocab traversal; three designs
    were tried, in order, each falsified by the next real measurement against
    Lei's fleet's ONLY known instance of the real bug (forum #398,
    2026-09-07). This is not a hypothetical caution -- every one of the first
    three shipped or nearly shipped before the next measurement corrected it:

    1. Plain FTS5 ``INSERT INTO nodes_fts(nodes_fts) VALUES('integrity-check')``.
       Tolerates ENGRAM's by-design retracted-row exclusion (a retracted node
       is deleted from the index while remaining present in ``nodes`` --
       deliberate, see ``rebuild_fts_index``'s docstring and #781), chosen
       for exactly that reason -- but reported CLEAN against a byte-copy of
       the one graph that actually had the bug. False negative, fairy-
       approved, pulled back before merge.
    2. ``rank=1`` (the "more thorough" content-verifying variant). Correctly
       caught that same real corruption, but false-positives on ANY graph
       with even one correctly-retracted node -- confirmed on a scratch DB
       with exactly one retracted row and nothing else wrong. Also confirmed
       NOT fixable by healing the mismatch after the fact: genuinely deleting
       the retracted rows from ``nodes`` in a scratch copy (so content and
       index agree retraction happened on both sides) did not clear the
       failure -- whatever it inspects survives content-table cleanup.
    3. A differential probe (plain ``MATCH`` vs ``MATCH ... ORDER BY rank``
       per term, retraction-immune by construction since retracted rows
       never enter a ``MATCH`` result set) over the top-k highest-document-
       frequency terms from ``nodes_fts_vocab``. Validated at k=30 against a
       fresh copy of the real corrupted graph -- caught the one poisoned
       term known at the time ("by", document-frequency rank 18 of 30).
       Shipped, fresh review round dispatched. THEN a full-vocabulary sweep
       of that same graph (all 26,745 terms, 1.5s) found 24 poisoned terms,
       not 1 -- "by" was the ONLY one in the top-30 by frequency; the other
       23 span mid/low frequency and bare numerals, uncorrelated with rank.
       No k a person would pick catches more than one of twenty-four, and a
       detector that fires and under-reports by 24x is worse than one that
       stays silent, because the count reads as a real measurement.

    So this function sweeps the FULL vocabulary, not a top-k sample --
    Kepler's ruling, and the measurement that forced it: full-vocab cost is
    negligible (1.5s over 26,745 terms on the largest known seat; 0.53s over
    13,805 terms and 33 retracted nodes on a second, healthy seat, zero false
    positives -- see the PR body for both). ``probe_k`` is kept as an escape
    hatch (``None`` = sweep everything, the default and the only mode that
    has been shown honest) for a future graph where full-vocab cost turns out
    not to be negligible -- do not lower it as a default without a fresh
    cost measurement on a graph at least as large as the ones above.

    Consumers put at risk by an undetected mismatch (deployed tree, recursive
    grep, 3 rows -- per #2678): ``engram_core._similar_existing_matches``
    (~line 6247, the check-before-derive dedup gate for ``add_observation``
    and lesson minting -- a ``DatabaseError`` here escapes its inner
    ``OperationalError`` catch to the outer ``except Exception`` and returns
    ``[]``, not a degraded result); ``hooks/engram-surface-hook.py``'s
    ``_query_attached_packs`` (ranks each attached pack's own db, fails open
    per pack by its own docstring); and the viz server's graph endpoint.
    This function only detects; it does not repair and does not touch
    ``_similar_existing_matches``'s exception handling -- both are separate,
    write-path-adjacent work (#2678 items 2/3), out of scope here.

    Returns one of FOUR statuses -- kept distinct rather than collapsed,
    because a caller must be able to tell "I found damage" from "I could
    not look" from "I never checked at all" (Ariadne's #2731 colleague-
    review refinement, forum #398, raised on top of her own earlier
    "never a silent pass" finding, before the same status value quietly
    swallowed the distinction one layer up from where her original
    finding fixed it):

      {"status": "unavailable", "reason": <str>} -- no ``nodes_fts`` or
          ``nodes_fts_vocab`` table to probe, or the probe itself could not
          run at all (any unexpected ``sqlite3.Error`` before any term was
          examined).
      {"status": "mismatch", "problems": [...], "unprobed": [...]}
          -- CONFIRMED ranking-path corruption: at least one term's plain
          MATCH succeeded but its ranked query raised
          ({"term", "error", "stage": "ranked_match"}). ``unprobed`` may
          also be present alongside (not classified further; see below) but
          never changes this status once ``problems`` is non-empty. The
          full list, not a boolean or a truncated sample (per Kepler's
          ruling: "report the count and the list, never a boolean" --
          design 3's top-k sample under-reported real damage by 24x, and a
          truncated list would repeat that mistake one level down). A real,
          actionable finding: consider ``rebuild_fts_index`` (own-substrate
          authority; snapshot first) -- though note its repair effectiveness
          against either failure class is unverified; re-run this check
          after to confirm.
      {"status": "partial", "unprobed": [...], "probed_terms": <int>}
          -- an UNKNOWN, not confirmed damage: every term that WAS fully
          probed (plain-matched AND ranked) came back clean, but at least
          one term's PLAIN (unranked) query itself raised ({"term", "error",
          "stage": "plain_match"}), so it was never reached by the ranked
          check at all. NOTE: ``probed_terms`` here is ``len(terms)`` -- the
          size of the full sweep, INCLUDING the unprobed term(s) -- not a
          count of how many were successfully checked; a caller wanting the
          latter must compute ``probed_terms - len(unprobed)``. Deliberately NOT
          classified as syntax-error-vs-corruption -- the error text is the
          same generic SQLITE_CORRUPT_VTAB message either way, and text-
          matching it would reintroduce the brittleness this design escaped
          -- just never silently dropped. On the default tokenizer no
          legitimate vocab term produces this (verified: embedded quotes,
          boolean operators, wildcards, punctuation, bare numerals all
          plain-match cleanly), so any entry here is itself worth
          investigating; damage bad enough to break even the unranked path
          would be worse than a "mismatch" entry, IF it turns out to be
          corruption rather than an untested tokenizer's real syntax
          restriction (bound: default tokenizer only -- see the exception
          handler's own comment). This status exists so that possibility
          is never silently reported as either "ok" (would hide a real
          unknown) or "mismatch" (would falsely confirm damage that was
          never actually observed, on a graph whose only sin might be a
          custom tokenizer this design hasn't been tested against).
      {"status": "ok", "probed_terms": <int>} -- every vocabulary term both
          plain-matched AND ranked clean, with nothing left unprobed at all;
          here (and only here) ``probed_terms`` equals the count that came
          back fully clean, since none were skipped (full sweep by default
          -- see ``probe_k`` above for when this is instead a sample).

    ``time_limit_s`` (optional, default None = no limit, exactly the behaviour above): a wall-clock bound in
    seconds on the sweep, for a caller that must not run unbounded against a large vocabulary (#2652 row 44).
    It is checked before each term; once reached the sweep stops and the answer is
      {"status": "partial", "reason": "time limit", "probed_terms": N, "total_terms": M}
    with N < M terms examined, plus ``unprobed`` when a plain-match failure was already recorded. It is an
    UNKNOWN, never "ok": the terms not reached were not checked. Confirmed damage found before the limit is
    still reported as "mismatch" (the limit never downgrades a finding); that answer then also carries
    ``reason`` / ``probed_terms`` / ``total_terms`` so the caller can see the sweep was cut short. A sweep that
    finishes every term is "ok" or the existing statuses, whether or not a limit was given.

    Never raises: every SQL call is guarded, and unlike the special-command
    designs this replaced, none of these are write-shaped -- no implicit
    transaction is opened, so there is nothing to roll back and no reason
    this needs write access at all (confirmed: works against a read-only
    connection, unlike the first design -- Ariadne's #2731 review caught
    that "never raises" was NOT actually true of that design, on exactly the
    paths that mattered most; fixed here by construction, not by narrowing
    the claim).
    """
    try:
        if _existing_fts_columns(conn) is None:
            return {"status": "unavailable", "reason": "nodes_fts table does not exist"}
        has_vocab = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes_fts_vocab'"
        ).fetchone()
        if not has_vocab:
            return {"status": "unavailable", "reason": "nodes_fts_vocab table does not exist"}

        if probe_k is None:
            terms = [row[0] for row in conn.execute("SELECT term FROM nodes_fts_vocab").fetchall()]
        else:
            terms = [
                row[0]
                for row in conn.execute(
                    "SELECT term FROM nodes_fts_vocab ORDER BY doc DESC LIMIT ?", (probe_k,)
                ).fetchall()
            ]

        problems = []
        unprobed = []
        deadline = None if time_limit_s is None else time.monotonic() + time_limit_s
        examined = 0
        for term in terms:
            if deadline is not None and time.monotonic() >= deadline:
                break
            examined += 1
            # Double-quoted so FTS5 treats the term as a literal phrase, not
            # query syntax -- a vocab term could itself collide with an FTS5
            # operator (e.g. "or", "not") if passed unquoted.
            quoted = f'"{term}"'
            try:
                plain_rows = conn.execute(
                    "SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH ?", (quoted,)
                ).fetchall()
            except sqlite3.Error as e:
                # Ariadne's colleague-review finding (#2731, forum #398):
                # this branch does NOT mean "term doesn't plain-match" in
                # general -- it's ANY error on the plain query, and on the
                # default tokenizer there is no legitimate occupant (tested:
                # embedded quotes, AND/OR/NOT/NEAR, *, colons, hyphens,
                # parens, bare numerals -- zero vocab terms raise on a quoted
                # plain MATCH). A term whose UNRANKED match itself raises is
                # corruption strictly worse than what "mismatch" reports
                # (bad enough to break even the simple path), and silently
                # `continue`-ing here made it byte-identical to a clean
                # sweep -- exactly the silent pass this function exists to
                # prevent. Recorded, never dropped. Deliberately NOT
                # classified by matching the error text against known
                # syntax-error strings -- SQLITE_CORRUPT_VTAB surfaces as
                # the same generic message this whole design has been
                # navigating, and text-matching it would reintroduce the
                # exact brittleness three prior designs were built to
                # escape. Bound: default tokenizer only: a custom or
                # trigram tokenizer is untested and may have a real
                # syntax-error case this branch would then also swallow the
                # WAY it did before.
                unprobed.append({"term": term, "error": str(e), "stage": "plain_match"})
                continue
            if not plain_rows:
                continue
            try:
                conn.execute(
                    "SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH ? ORDER BY rank",
                    (quoted,),
                ).fetchall()
            except sqlite3.Error as e:
                problems.append({"term": term, "error": str(e), "stage": "ranked_match"})

        # Ariadne's #2731 forum #398 refinement, raised before her colleague
        # read on 4e4436d converged: an unprobed term is an UNKNOWN, not a
        # confirmed problem -- collapsing both into "mismatch" would (on an
        # untested custom/trigram tokenizer, where a legitimate plain-match
        # syntax error might exist) reintroduce the false-positive shape
        # that killed design 2, one layer up in the reporting rather than
        # the probe. "mismatch" means confirmed damage found (problems is
        # non-empty); "partial" means everything probed came back clean but
        # something could not be checked at all (unprobed non-empty,
        # problems empty) -- a caller must be able to tell "I found damage"
        # from "I could not look", and only a distinct status value keeps
        # that true even for a caller who checks status alone rather than
        # reading the whole dict.
        cut_short = examined < len(terms)
        if problems:
            status = "mismatch"
        elif unprobed or cut_short:
            status = "partial"
        else:
            status = "ok"
        result = {"status": status}
        if cut_short:
            result["reason"] = "time limit"
        if problems:
            result["problems"] = problems
        if unprobed:
            result["unprobed"] = unprobed
        if cut_short:
            result["probed_terms"] = examined
            result["total_terms"] = len(terms)
        elif status in ("ok", "partial"):
            result["probed_terms"] = len(terms)
        return result
    except sqlite3.Error as e:
        return {"status": "unavailable", "reason": str(e)}


# Per-column spec for which ``nodes`` rows are kept OUT of ``nodes_fts`` (#2746):
# (column, exclude predicate, indexable predicate). Order is the SQL order.
_FTS_ROW_SPEC: tuple = (
    ("status", "status = 'retracted'", "status IS NOT 'retracted'"),
    ("is_current", "is_current = 0", "is_current IS NOT 0"),
)


def _fts_row_predicates(columns) -> tuple:
    """Return ``(exclude_sql, indexable_sql)`` for the ``nodes`` columns present.

    Single source of the FTS row contract shared by ``rebuild_fts_index``
    (step 2 deletes the ``exclude_sql`` rows from the index) and
    ``verify_roundtrip`` (its parity count is the ``indexable_sql`` rows), so
    the two cannot drift apart (#2746). Each condition is included only if its
    column exists (minimal fixtures omit either); with neither column both
    values are None (nothing to exclude; every row is indexable).

    The two forms are deliberately NOT mechanical negations of each other:
    ``NOT (a OR b)`` is NULL for a row whose status or is_current is NULL, so
    such a row would fall out of BOTH sets. ``exclude_sql`` uses ``=`` (NULL ->
    not excluded, matching the sync triggers' ``NEW.is_current = 0``) and
    ``indexable_sql`` uses the null-safe ``IS NOT``, so the two are an exact
    partition of the rows even with NULLs.
    """
    present = [(ex, ix) for col, ex, ix in _FTS_ROW_SPEC if col in columns]
    if not present:
        return (None, None)
    return (
        " OR ".join(ex for ex, _ in present),
        " AND ".join(ix for _, ix in present),
    )


def rebuild_fts_index_on_conn(conn: sqlite3.Connection, label: str = "<connection>") -> bool:
    """``rebuild_fts_index`` on a connection the CALLER owns (#3879): the same
    rebuild, but it neither opens, commits nor closes anything. Every change stays
    in the caller's open transaction until the caller commits or rolls back.
    ``label`` only names the store in the repair log line (and must be non-empty).
    There is ONE body: this is ``rebuild_fts_index(label, conn=conn)``.
    """
    return rebuild_fts_index(label, conn=conn)


def rebuild_fts_index(db_path: str, *, conn: "sqlite3.Connection | None" = None) -> bool:
    """Rebuild the FTS5 index from the current rows of ``nodes`` (post-restore).

    ``conn`` (keyword-only, #3879): rebuild on this caller-owned connection
    instead of opening ``db_path``; nothing is committed or closed here, the
    caller's transaction holds the change. ``db_path`` is then only a label.
    Without ``conn`` the behaviour is exactly the original: open, rebuild,
    commit, close.

    Self-contained restore-path fix (#781): creates the FTS table if absent,
    rebuilds from all current ``nodes`` rows (so retracted rows are present in
    the index immediately after rebuild), then 'delete'-inserts each retracted
    row AND each superseded row (``is_current=0``, #2746) to exclude it from
    the index (this succeeds only because rebuild just populated them —
    delete-on-empty is the crash).  Superseded rows are excluded because the
    live sync trigger ``nodes_fts_supersede_remove`` removes a row from the
    index the moment it goes ``is_current=0``; a rebuilt graph must agree with
    a live-written one.  Both conditions are selected in ONE query / ONE
    delete pass (``status='retracted' OR is_current=0``): a retracted row is
    usually also non-current, and a second 'delete' on an already-excluded
    rowid raises SQLITE_CORRUPT_VTAB (#2742).  Each condition is applied only
    if its column exists in ``nodes`` (legacy fixtures).  Finally restores
    PRAGMA user_version to the value it had on entry (#2087): the incoming
    version is read before the rebuild and written back after, so a
    already-migrated live DB (user_version 2 or 3) is not silently downgraded
    to 1 — a downgrade that would make _run_db_one_time_setup's migration-2/3
    blocks re-run on the next call, since #2080's startup self-heal invokes
    this function mid-setup, before those later migration blocks are gated.
    The one exception is an incoming version of 0 (a genuinely fresh/
    pre-migration DB, or a legacy DB that predates the #274 migration gate):
    there the original intent of this PRAGMA — marking FTS schema v1 present
    so the server's one-shot #274 migration gate is satisfied and does not
    re-fire — still applies, so the version is bumped to at least 1.

    Order is load-bearing: rebuild THEN delete (not delete THEN rebuild, which
    is the original crash path).

    Column list is single-sourced from NODES_FTS_COLUMNS (#2077), intersected
    with whatever columns ``nodes`` actually has — real ENGRAM DBs always carry
    all five (engram_core's ALTER TABLE ADD COLUMN backfill guarantees it);
    minimal/legacy test fixtures that only carry claim/quoted_text/
    interpretation still get a 3-column index rather than failing outright.

    Detect-and-repair (#2077 consequence 2): if a ``nodes_fts`` table already
    exists with a column set that doesn't match the canonical target (e.g. a
    stale 3-column table left behind by the pre-fix rebuild path), that stale
    table is dropped and recreated from the canonical list before reindexing.
    This is logged loudly — never a silent no-op — because `CREATE TABLE IF
    NOT EXISTS` would otherwise leave the graph permanently under-indexed.

    Returns True if the rebuild ran, False if the ``nodes`` table does not
    exist (the DB is not ENGRAM-shaped — nothing to do).

    Note: nodes_fts uses content='nodes' (external-content FTS5) with
    deliberate index-side deletion of retracted and superseded rows (matching
    the live sync triggers, #2746).  FTS5's 'integrity-check' therefore always
    reports "malformed" on a graph with retractions or supersessions — this is
    expected by design (#781).

    Guard (#2186): SQLite treats an empty string ``db_path`` as "open a
    private temporary scratch database" rather than an error — it does not
    raise. Callers that derive ``db_path`` from
    ``conn.execute("PRAGMA database_list").fetchone()[2]`` get an empty
    string for an in-memory connection (``:memory:``, or a temp DB never
    attached to a file), so an unguarded ``rebuild_fts_index("")`` would
    silently rebuild an unrelated scratch database while the real
    connection stays under-indexed. Reject a falsy ``db_path`` up front,
    loudly, so this is a named refusal rather than a silent no-op against
    the wrong database.
    """
    if not db_path:
        raise ValueError(
            "rebuild_fts_index: db_path is empty — refusing to open an "
            "implicit SQLite scratch database. This usually means the "
            "caller derived the path from PRAGMA database_list on an "
            "in-memory connection (empty string for :memory: / an "
            "unattached temp DB). Pass a real file path, or skip the "
            "rebuild entirely for in-memory connections."
        )
    owns_conn = conn is None
    if owns_conn:
        conn = sqlite3.connect(db_path)
    try:
        # Bail early if this isn't an ENGRAM-shaped DB.
        has_nodes = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
        ).fetchone()
        if not has_nodes:
            return False

        # #2087: capture the incoming user_version before the rebuild so it
        # can be restored afterward instead of unconditionally overwritten.
        incoming_user_version = conn.execute("PRAGMA user_version").fetchone()[0]

        # Create the FTS table if it was stripped from the dump (it always is).
        # Guard: only create if nodes has the three original required columns
        # (claim, quoted_text, interpretation).  Minimal test fixtures may
        # have a stripped-down nodes schema; we skip creation for those.
        node_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(nodes)").fetchall()
        }
        fts_required_cols = {"claim", "quoted_text", "interpretation"}
        has_fts_cols = fts_required_cols.issubset(node_cols)
        if not has_fts_cols:
            # nodes schema is incomplete — cannot create or rebuild FTS safely.
            return True  # Still report True: nodes exists, we just can't index.

        # Canonical target columns: NODES_FTS_COLUMNS intersected with what
        # `nodes` actually has, preserving declared order.
        target_cols = [c for c in NODES_FTS_COLUMNS if c in node_cols]

        existing_cols = _existing_fts_columns(conn)
        if existing_cols is not None and existing_cols != target_cols:
            print(
                f"[rebuild_fts_index] repairing under-indexed nodes_fts on {db_path}: "
                f"existing columns {existing_cols} != canonical {target_cols} "
                "— dropping and rebuilding from the canonical column list.",
                file=sys.stderr,
            )
            conn.execute("DROP TABLE IF EXISTS nodes_fts_vocab")
            conn.execute("DROP TABLE IF EXISTS nodes_fts")

        cols_sql = ", ".join(target_cols)
        conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
                {cols_sql},
                content='nodes', content_rowid='rowid'
            )
            """
        )

        # Step 1: rebuild — populates the index from ALL nodes rows, including
        # retracted ones (external-content 'rebuild' mirrors the content table).
        # Exception-path safety (verified by fault injection, #2113 review):
        # this INSERT opens SQLite's implicit transaction; if anything below
        # raises before the commit, conn.close() in the finally ROLLS BACK the
        # rebuild AND the user_version restore together. Do not add an early
        # conn.commit() between here and the version restore — that would
        # split the transaction and let a mid-repair crash strand the version.
        conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild')")

        # Step 2: delete-insert retracted AND superseded rows — succeeds because
        # they were just populated by the rebuild above.  On an empty index this would raise
        # sqlite3.DatabaseError ("database disk image is malformed") — the exact
        # crash that step 1 prevents.
        # #2746: superseded rows (is_current=0) are excluded too, matching the
        # nodes_fts_supersede_remove trigger. ONE query / ONE delete pass: a row
        # can be retracted AND non-current, and a second 'delete' on an
        # already-excluded rowid raises SQLITE_CORRUPT_VTAB (#2742).
        # Guard: each condition is used only if its column exists (minimal test
        # fixtures may omit either; real ENGRAM DBs always have both). If
        # neither exists, step 2 is skipped.
        exclude_sql, _indexable_sql = _fts_row_predicates(node_cols)
        if exclude_sql is not None:
            select_cols_sql = ", ".join(f"COALESCE({c}, '')" for c in target_cols)
            retracted = conn.execute(
                f"SELECT rowid, {select_cols_sql} FROM nodes WHERE {exclude_sql}"
            ).fetchall()
            insert_cols_sql = ", ".join(target_cols)
            placeholders_sql = ", ".join(["?"] * (len(target_cols) + 1))
            for row in retracted:
                conn.execute(
                    f"INSERT INTO nodes_fts(nodes_fts, rowid, {insert_cols_sql}) "
                    f"VALUES ('delete', {placeholders_sql})",
                    row,
                )

        # Step 3: restore the incoming user_version rather than unconditionally
        # overwriting it (#2087). PRAGMA statements do not accept bound
        # parameters (SQL grammar), so the value is interpolated; it is a
        # Python int read from this same DB via PRAGMA and is never
        # caller-supplied. user_version is per-database state persisted in the
        # file header — which is exactly why it must survive the rebuild
        # rather than be overwritten.
        # incoming_user_version == 0 means a genuinely fresh/pre-migration DB
        # (or a legacy DB predating the #274 gate) — preserve the original
        # intent of gating the server's #274 migration so it doesn't re-fire
        # by bumping to at least 1. Any incoming version >= 1 passes through
        # unchanged (max(...) is a no-op there).
        restored_user_version = max(incoming_user_version, 1)
        conn.execute(f"PRAGMA user_version = {restored_user_version}")

        if owns_conn:
            conn.commit()
        return True
    finally:
        if owns_conn:
            conn.close()


def verify_roundtrip(src_db_path: str) -> dict:
    """Self-check: dump ``src_db_path``, restore to a temp DB, and confirm the
    base rows survive (``ROWS_NOT_DUMPED_TABLES`` must come back empty) and the
    FTS index rebuilds to identical hit counts.

    Returns a report dict; raises AssertionError on any divergence. Used by the
    test suite and the cleanup script's lossless-verify step (replacing the
    sqlite3-CLI verify). Does not modify the source DB.
    """
    import re

    src = sqlite3.connect(src_db_path)
    base_tables = [
        r[0]
        for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'nodes_fts%' AND name NOT LIKE 'vec_nodes%' "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    orig_counts = {t: 0 if t in ROWS_NOT_DUMPED_TABLES else src.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                   for t in base_tables}
    has_fts = src.execute("SELECT sql FROM sqlite_master WHERE name='nodes_fts'").fetchone()
    fts_sql = has_fts[0] if has_fts else None
    fts_hits_orig = (
        src.execute("SELECT count(*) FROM nodes_fts WHERE nodes_fts MATCH 'migration'").fetchone()[0]
        if fts_sql
        else None
    )
    src.close()

    dump_path = tempfile.mktemp(suffix=".sql")
    recon_path = tempfile.mktemp(suffix=".db")
    try:
        stats = dump_stripped(src_db_path, dump_path)
        # belt-and-suspenders: no derived-TABLE STATEMENT should remain.
        # Anchored at the statement keyword + table target so that node content
        # which *mentions* "vec_nodes" or "nodes_fts" in its text does NOT match
        # (e.g. INSERT INTO "nodes" VALUES(... 'vec_nodes virtual table ...')).
        # Only lines whose statement target IS the derived table will match.
        guard = re.compile(
            r'^\s*(CREATE\s+(VIRTUAL\s+)?TABLE\s+(IF\s+NOT\s+EXISTS\s+)?["\']?(vec_nodes|nodes_fts)'
            r'|INSERT\s+INTO\s+["\']?(vec_nodes|nodes_fts)'
            r'|CREATE\s+TRIGGER\s+["\']?(vec_nodes|nodes_fts))',
            re.IGNORECASE,
        )
        leaked = [ln for ln in open(dump_path) if guard.search(ln)]
        assert not leaked, f"derived-table statements leaked into dump: {leaked[:2]}"

        rc = sqlite3.connect(recon_path)
        rc.executescript(open(dump_path).read())
        for t in base_tables:
            got = rc.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            assert got == orig_counts[t], f"{t}: {got} != {orig_counts[t]}"
        null_emb = rc.execute("SELECT count(*) FROM nodes WHERE embedding IS NULL").fetchone()[0]
        total = rc.execute("SELECT count(*) FROM nodes").fetchone()[0]
        assert null_emb == total, f"embeddings not fully stripped: {null_emb}/{total}"

        fts_ok = None
        fts_ok_orig = None
        if fts_sql:
            # Capture fts_ok_orig immediately so it is available in any AssertionError
            # context below (if the parity assert fires, fts_hits_orig is already
            # measured; without this assignment here it would stay None and obscure
            # the pollution signal in production backup logs).
            fts_ok_orig = fts_hits_orig

            # Close rc before calling rebuild_fts_index — the helper manages its
            # own connection to recon_path and must not race a live connection.
            rc.close()
            rebuild_fts_index(recon_path)
            rc = sqlite3.connect(recon_path)

            # Structural parity assertion: every indexable row (neither retracted
            # nor superseded, #2746) must be in the index, and every retracted or
            # superseded row must be excluded.  This is the invariant
            # rebuild_fts_index actually guarantees.
            #
            # #727: the old assertion (hits >= fts_hits_orig) is INVERTED under
            # index pollution — a CLEAN rebuild on the recon legitimately returns
            # FEWER hits than a POLLUTED live source index (Borges confirmed
            # live=137 with 2 retracted matches, clean=135 on his graph).  The >=
            # would false-fail exactly when the source index is polluted and the
            # recon is correct.  Replaced with the structural invariant below.
            recon_cols = {
                row[1]
                for row in rc.execute("PRAGMA table_info(nodes)").fetchall()
            }
            # Indexable = NOT retracted AND NOT superseded (is_current=0): the
            # contract rebuild_fts_index (step 2) and the live sync triggers
            # share (#2746). Each condition applies only if its column exists
            # (minimal fixtures omit either); with neither, all nodes count.
            # IS NOT is SQLite's null-safe complement of IS: a NULL status or
            # NULL is_current row evaluates TRUE (counted as indexed), matching
            # rebuild_fts_index, which only excludes status='retracted' or
            # is_current=0 -- NULL rows stay in the index. Using != would give
            # NULL (not TRUE) for them, undercounting expected_fts_count and
            # causing a false AssertionError.
            _exclude_sql, indexable_sql = _fts_row_predicates(recon_cols)
            expected_sql = "SELECT count(*) FROM nodes"
            if indexable_sql is not None:
                expected_sql += f" WHERE {indexable_sql}"
            expected_fts_count = rc.execute(expected_sql).fetchone()[0]
            # FTS5 external-content note: SELECT count(*) FROM nodes_fts returns the
            # total rows in the content table (including tombstoned/retracted rows),
            # not the indexed-document count.  nodes_fts_docsize has exactly one row
            # per non-deleted document — this is the correct structural invariant.
            actual_fts_count = rc.execute(
                "SELECT count(*) FROM nodes_fts_docsize"
            ).fetchone()[0]
            assert actual_fts_count == expected_fts_count, (
                f"FTS structural parity failed: nodes_fts_docsize has {actual_fts_count} rows, "
                f"expected {expected_fts_count} (non-retracted, non-superseded nodes); "
                f"source fts_hits_orig={fts_ok_orig}"
            )

            # Probe-term hit counts are informational only — NOT used to gate pass/fail.
            # fts_hits_orig: source probe count (may include retracted-row pollution).
            # fts_hits: recon probe count (definitionally clean post rebuild_fts_index).
            # The delta between the two surfaces any pollution in the source index —
            # diagnostic signal that exposed the whole #727 mechanism.
            # Skip diagnostic probe when source returned 0 hits — trivially uninformative.
            if fts_hits_orig:
                fts_ok = rc.execute(
                    "SELECT count(*) FROM nodes_fts WHERE nodes_fts MATCH 'migration'"
                ).fetchone()[0]
            else:
                fts_ok = 0
        rc.close()
        return {
            **stats,
            "base_tables": len(base_tables),
            "nodes": orig_counts.get("nodes"),
            "fts_hits": fts_ok,
            "fts_hits_orig": fts_ok_orig,
            "ok": True,
        }
    finally:
        for p in (dump_path, recon_path):
            try:
                os.unlink(p)
            except OSError:
                pass


# `\Z`, not `$`: `$` also matches just before a trailing newline, and a name ending in one is not ours.
_ORPHAN_NAME_RE = re.compile(r"^\.engram-bk-[A-Za-z0-9_]+\.snap\.db(-wal|-shm|-journal)?\Z")
_ORPHAN_SAMPLE_MAX = 20
_ORPHAN_ERROR_MESSAGES_MAX = 5


def reclaim_orphan_backup_temps(
    directory,
    *,
    sidecar_min_age_s: float = 86400,
    main_min_age_s: float = 7 * 86400,
    include_mains: bool = True,
    apply: bool = False,
    cap: int = 100_000,
    allow_over_cap: bool = False,
) -> dict:
    """Repair for installs that already leaked ``.engram-bk-*.snap.db`` temp copies (#4957).

    The leak is fixed in ``dump_stripped``; this removes what older versions left behind. It is NEVER run
    automatically: only the ``reclaim-temps`` CLI subcommand calls it, and it is a dry run unless ``apply``.

    Looks at the entries of ``directory`` only (not recursive), regular files only (a symlink is never
    followed or removed), and only names that FULLY match
    ``.engram-bk-<[A-Za-z0-9_]+>.snap.db`` plus an optional ``-wal`` / ``-shm`` / ``-journal``.

    A candidate is:
      * a sidecar whose main ``.snap.db`` does not exist beside it and whose own mtime is older than
        ``sidecar_min_age_s``; or
      * (``include_mains``) a main older than ``main_min_age_s``, and its own sidecars whatever their age
        (a dump killed mid-run leaves a main plus a ``-journal``, which the first rule never catches).

    More than ``cap`` candidates and not ``allow_over_cap``: nothing is deleted and ``skipped_reason`` says so.
    An unlink error is counted, never raised, never retried. Streams with ``os.scandir`` (never a list of every
    entry; the leaked directory in the report held 1.27 million files). ``scanned`` counts the entries the
    count pass saw. The delete passes never go past that count: successful deletions stop at ``candidates``,
    and while at most ``cap`` names were counted only those names are deleted; a matching file that appeared
    between the passes is left alone and counted in ``skipped_new``. The explicit over-cap mode
    (``allow_over_cap=True`` with more than ``cap`` candidates, the user's own choice) keeps no name set, because
    that set could be millions of names: its contract is "delete every candidate that still classifies at sweep
    time", still never more than the counted number of deletions. Returns counts and bytes, plus a
    ``sample`` of at most 20 candidate names and up to 5 ``error_messages``.

    Raises ``ValueError`` (deleting nothing) when ``directory`` is missing, not a directory, or a symlink.
    """
    directory = os.fspath(directory)
    if os.path.islink(directory):
        raise ValueError(f"{directory} is a symlink; refusing to sweep it")
    if not os.path.exists(directory):
        raise ValueError(f"{directory} does not exist")
    if not os.path.isdir(directory):
        raise ValueError(f"{directory} is not a directory")
    real_dir = os.path.realpath(directory)
    now = time.time()

    def classify(entry):
        """Return (kind, size) for a candidate entry (kind 'sidecar' or 'main'), else None."""
        m = _ORPHAN_NAME_RE.match(entry.name)
        if not m:
            return None
        try:
            if not entry.is_file(follow_symlinks=False):
                return None
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return None
        age = now - st.st_mtime
        if m.group(1) is None:  # a main
            if include_mains and age > main_min_age_s:
                return "main", st.st_size
            return None
        main_name = entry.name[: -len(m.group(1))]
        main_path = os.path.join(directory, main_name)
        if os.path.lexists(main_path):
            # Its main is here: a candidate only when that main is itself an old, regular main we sweep.
            if include_mains and _is_old_regular(main_path, now, main_min_age_s):
                return "sidecar", st.st_size
            return None
        if age > sidecar_min_age_s:
            return "sidecar", st.st_size
        return None

    report = {
        "directory": directory,
        "scanned": 0,
        "candidates": 0,
        "candidate_bytes": 0,
        "deleted": 0,
        "deleted_bytes": 0,
        "skipped_reason": None,
        "errors": 0,
        "error_messages": [],
        "sample": [],
        "skipped_new": 0,
    }
    # Names seen by the count pass, remembered only while they number at most ``cap`` (so the memory is
    # bounded by the cap); None once there are more, and then the delete passes are bounded by the count.
    counted = set()
    # Pass 1: count. Nothing is deleted before the cap is known.
    with os.scandir(directory) as it:
        for entry in it:
            report["scanned"] += 1
            c = classify(entry)
            if c is None:
                continue
            report["candidates"] += 1
            report["candidate_bytes"] += c[1]
            if counted is not None:
                counted.add(entry.name)
                if len(counted) > cap:
                    counted = None
            if len(report["sample"]) < _ORPHAN_SAMPLE_MAX:
                report["sample"].append(entry.name)
    if not apply or report["candidates"] == 0:
        return report
    if report["candidates"] > cap and not allow_over_cap:
        report["skipped_reason"] = (
            f"{report['candidates']} candidates > cap {cap}; rerun with --allow-over-cap"
        )
        return report

    def sweep(kind):
        with os.scandir(directory) as it:
            for entry in it:
                # Never go past what the count pass counted. While the counted names are remembered, a
                # matching name the count pass did not see (it appeared between the passes) is left alone and
                # reported in ``skipped_new``, wherever it falls in the directory order, so this check comes
                # BEFORE the bound below. The bound is a hard counter of successful DELETIONS that stops at
                # ``candidates`` (a candidate that vanished between the passes frees no slot for a new file,
                # because only a deletion spends one). Once it is reached the scan continues without deleting,
                # so a new name listed after the last deletion is still reported.
                c = classify(entry)
                if c is None or c[0] != kind:
                    continue
                if counted is not None and entry.name not in counted:
                    report["skipped_new"] += 1
                    continue
                if report["deleted"] >= report["candidates"]:
                    continue
                path = os.path.join(directory, entry.name)
                try:
                    if os.path.dirname(os.path.realpath(path)) != real_dir:
                        raise OSError(f"{entry.name} does not resolve inside {real_dir}")
                    os.unlink(path)
                except FileNotFoundError:
                    continue  # someone else removed it first: nothing to do, not an error
                except OSError as exc:
                    report["errors"] += 1
                    if len(report["error_messages"]) < _ORPHAN_ERROR_MESSAGES_MAX:
                        report["error_messages"].append(f"{entry.name}: {exc}")
                else:
                    report["deleted"] += 1
                    report["deleted_bytes"] += c[1]

    # Sidecars first, then mains: a sidecar judged by its old main must go before that main does.
    sweep("sidecar")
    sweep("main")
    return report


def _is_old_regular(path: str, now: float, min_age_s: float) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and (now - st.st_mtime) > min_age_s


def _reclaim_cli(args) -> int:
    import engram_home_resolver

    dirs = list(args.dir or [])
    if not dirs:
        try:
            home = os.fspath(engram_home_resolver.engram_home())
        except ValueError as exc:
            print(f"reclaim-temps: {exc}", file=sys.stderr)
            return 2
        if os.path.islink(home):
            print(f"reclaim-temps: data directory {home} is a symlink; refusing", file=sys.stderr)
            return 2
        if not os.path.isdir(home):
            print(f"reclaim-temps: data directory {home} does not exist", file=sys.stderr)
            return 2
        dirs = [home]
        pending = os.path.join(home, "db-backup", ".pending")
        if os.path.lexists(pending):
            dirs.append(pending)
        else:
            print(f"{pending}: absent, skipped")
    # Validate every target before touching any.
    for d in dirs:
        if os.path.islink(d):
            print(f"reclaim-temps: {d} is a symlink; refusing", file=sys.stderr)
            return 2
        if not os.path.exists(d):
            print(f"reclaim-temps: {d} does not exist", file=sys.stderr)
            return 2
        if not os.path.isdir(d):
            print(f"reclaim-temps: {d} is not a directory", file=sys.stderr)
            return 2
    print("mode: " + ("APPLY" if args.apply else "dry run (nothing is deleted; add --apply)"))
    had_errors = False
    for d in dirs:
        rep = reclaim_orphan_backup_temps(
            d,
            include_mains=not args.no_mains,
            apply=args.apply,
            cap=args.cap,
            allow_over_cap=args.allow_over_cap,
        )
        print(
            f"{rep['directory']}: scanned={rep['scanned']} candidates={rep['candidates']} "
            f"bytes={rep['candidate_bytes']} deleted={rep['deleted']} deleted_bytes={rep['deleted_bytes']} "
            f"errors={rep['errors']}"
        )
        if rep["skipped_reason"]:
            print(f"  skipped: {rep['skipped_reason']}")
        if rep["skipped_new"]:
            print(f"  left alone: {rep['skipped_new']} matching file(s) that appeared after the count")
        if rep["errors"]:
            had_errors = True
        for m in rep["error_messages"]:
            print(f"  error: {m}")
        if not args.apply:
            for name in rep["sample"]:
                print(f"  would delete: {name}")
    # Exit 1 only when --apply could not remove some candidate; a dry run, a clean run and a cap skip are 0.
    return 1 if (args.apply and had_errors) else 0


# --- the CLI and the live store (#5093, part of #2652, ledger rows 3, 5, 6) -----------------------------
# ONE flag covers the verbs that READ a store: `verify` and `dump`. `rebuild-fts` writes in place, so no
# snapshot can serve it: it refuses this home's store whatever the flag says.
CLI_OWNER_FLAG_KEY = "engram_backup_cli_reads_via_owner"
_CLI_OWNER_TMP_PREFIX = ".engram-cli-owner-"
_CLI_OWNER_SNAPSHOT_NAME = "knowledge.snap.db"
# Older than this, a `.engram-cli-owner-*` dir is an orphan of a killed run. A JUDGEMENT, not a measurement: one
# run takes about a minute, so 6 h cannot catch a live run (the same bound as U15's `.engram-bk-owner-*` sweep).
_CLI_OWNER_TMP_STALE_SECONDS = 6 * 3600


class CliOwnerError(RuntimeError):
    """The owner could not give a CLI verb its snapshot (flag ON). Raised by the shared owner-read helper and
    answered with exit 1, never with a direct read of the live store: a result that silently came from
    somewhere else, or from a half-written snapshot, is the failure this exists to prevent."""


def _cli_owner_unreadable(exc: BaseException) -> None:
    # Duplicates `_owner_read._report_flag_failure` (same line, same sanitising) on purpose: the helper module
    # itself may be what failed to import, so this cannot call it.
    cls = "".join(ch if ch.isprintable() else "?" for ch in type(exc).__name__)[:80]
    sys.stderr.write(f"engramd.{CLI_OWNER_FLAG_KEY}: engramd_owner_flags failed: {cls}\n")


def _cli_owner_read_module():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.append(here)  # append, not insert(0): see backup_knowledge_db.py (#2565)
    from tools import _owner_read as owner_read

    return owner_read


def _sweep_stale_cli_owner_tmpdirs() -> None:
    """Remove `.engram-cli-owner-*` dirs a killed `verify`/`dump` left in the system temp dir (#5105), through
    the shared `_owner_read.sweep_stale_tmpdirs` the flag gate already loads. Prints to STDERR only (stdout of
    the verbs is unchanged) and never fails the command: a failure is one warning line; a helper module that
    cannot be imported skips the sweep silently (the gate prints its own line for that)."""
    try:
        owner_read = _cli_owner_read_module()
    except Exception:
        return  # any load failure (ImportError, a RuntimeError or SyntaxError at module top level): the flag gate
        # around the same load prints its own single line, so the sweep adds none and never fails the command
    try:
        res = owner_read.sweep_stale_tmpdirs(tempfile.gettempdir(), _CLI_OWNER_TMP_PREFIX,
                                             _CLI_OWNER_TMP_STALE_SECONDS)
    except Exception as exc:
        print(f"warning: stale CLI owner temp-dir sweep failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    for path, age in res.removed:
        print(f"removed stale CLI owner temp dir: {path} (age {age / 3600:.0f}h)", file=sys.stderr)
    if res.error is not None:
        print(f"warning: stale CLI owner temp-dir sweep failed: {res.error}", file=sys.stderr)


def _cli_owner_applies(src_db: str):
    """(owner_read, spec) when `engramd.engram_backup_cli_reads_via_owner` is ON and `src_db` is this home's
    store, else None. The flag is read ONLY through the shared resolver (`tools/_owner_read.flag_applies`);
    anything that stops it being read (the helper module missing, a relative ENGRAM_HOME, a broken runtime
    bundle) reads as OFF with ONE stderr line, so the verbs keep working exactly as before."""
    try:
        owner_read = _cli_owner_read_module()
        spec = owner_read.OwnerReadSpec(
            flag_key=CLI_OWNER_FLAG_KEY,
            error_cls=CliOwnerError,
            home=owner_read.engram_home(),
            never_empty="Did not fall back to reading the live store directly: nothing was done.",
        )
    except Exception as exc:
        _cli_owner_unreadable(exc)
        return None
    if owner_read.flag_applies(spec, Path(src_db)):
        return owner_read, spec
    return None


def _run_on_owner_snapshot(src_db: str, run) -> int:
    """The ONE gate for the verbs that read a store (`verify`, `dump`), so they cannot drift. `run(path)`
    does the verb's work on `path` and returns the exit code.

    Flag OFF (the default), or `src_db` is any file but this home's store: `run(src_db)`, today's behaviour.
    Flag ON and `src_db` is this home's store: ONE owner snapshot into a 0700 temp dir, `run(<copy>)`, the
    copy removed on every exit; the live store is never opened, and an owner that is down, refusing,
    indeterminate or malformed is exit 1 with one stderr line, never a fallback to a direct read (turn the
    flag OFF for that).

    The store is recognised by `flag_applies`' resolver (one definition, resolved paths): a symlink or a
    relative spelling of it counts, a HARD link to it does not (it has its own realpath). That is accepted
    for these read verbs; `rebuild-fts`, which writes, needed the stronger `samefile` check.

    A SIGKILL mid-run skips the `finally` and leaves one full-store copy in the temp dir, so every run starts
    by sweeping the stale ones (#5105): `.engram-cli-owner-*`, older than 6 h, on BOTH flag paths (an orphan
    outlives a flag turned back OFF), before the flag is read and before this run's own `mkdtemp`."""
    _sweep_stale_cli_owner_tmpdirs()
    applies = _cli_owner_applies(src_db)
    if applies is None:
        return run(src_db)
    owner_read, spec = applies
    tmpdir = tempfile.mkdtemp(prefix=_CLI_OWNER_TMP_PREFIX)  # 0700 by construction
    try:
        os.chmod(tmpdir, 0o700)
        try:
            snap = owner_read.snapshot(spec, Path(os.path.abspath(tmpdir)) / _CLI_OWNER_SNAPSHOT_NAME)
        except CliOwnerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return run(str(snap))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _verify_cli(src_db: str) -> int:
    def run(path: str) -> int:
        rep = verify_roundtrip(path)
        print(f"round-trip OK: nodes={rep['nodes']} fts_hits={rep['fts_hits']} "
              f"dump={rep['bytes']/1024/1024:.2f}MB stmts={rep['statements']}")
        return 0

    return _run_on_owner_snapshot(src_db, run)


def _dump_cli(src_db: str, out_sql: str) -> int:
    def run(path: str) -> int:
        stats = dump_stripped(path, out_sql)
        print(f"dump: {stats['statements']} stmts, {stats['bytes']/1024/1024:.2f} MB "
              f"(fts_excluded={stats['fts_excluded']} vec_excluded={stats['vec_excluded']})")
        return 0

    return _run_on_owner_snapshot(src_db, run)


def _rebuild_fts_cli(db: str) -> int:
    """`rebuild-fts` REWRITES the store it is given, so it refuses this home's store always (flag-independent,
    no owner probe): the live store is not rebuilt by this command; the owner's rebuild path is migrated
    separately (S-2, ledger row 5). Same shape and exit code as `tools/s2_clause_sheet.py`
    `_refuse_live_store` (2, a `refused:` line); the path test is the shared resolver's, by RESOLVED path,
    plus `os.path.samefile` (when both paths exist): a hard link has its own realpath but is the store's
    inode, and this verb rewrites in place. If the test cannot be made (a relative ENGRAM_HOME, the helper
    missing, a `samefile` OSError), the command refuses too: it cannot tell."""
    try:
        owner_read = _cli_owner_read_module()
        home = owner_read.engram_home()
        is_home = owner_read.is_home_store(home, db)
        live = home / "knowledge.db"
        if not is_home and os.path.exists(db) and live.exists():
            is_home = os.path.samefile(db, live)
    except Exception as exc:
        print(f"refused: cannot tell whether {db} is this home's store ({type(exc).__name__}: {exc}); "
              f"run rebuild-fts on a copy of the store", file=sys.stderr)
        return 2
    if is_home:
        print(f"refused: {db} is this home's store, or a link to it ({live}); rebuild-fts rewrites the "
              f"database in place, so run it on a copy (a backup-API copy in a scratch directory)",
              file=sys.stderr)
        return 2
    ran = rebuild_fts_index(db)
    print("FTS rebuilt" if ran else "no nodes_fts table to rebuild")
    return 0


def _main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="engram_backup", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dump", help="Write a regenerable-stripped SQL dump.")
    d.add_argument("src_db")
    d.add_argument("out_sql")
    r = sub.add_parser("rebuild-fts", help="Rebuild the FTS index from current rows.")
    r.add_argument("db")
    v = sub.add_parser("verify", help="Self-check the dump→restore→FTS-rebuild round-trip.")
    v.add_argument("src_db")
    rt = sub.add_parser(
        "reclaim-temps",
        help="Sweep orphan .engram-bk-*.snap.db temp copies (#4957). Dry run unless --apply.",
    )
    rt.add_argument("--apply", action="store_true", help="Delete the candidates (default: dry run).")
    rt.add_argument("--allow-over-cap", action="store_true", help="Delete even when candidates exceed --cap. In this mode no list of counted names is kept: every candidate that still matches at sweep time is deleted (never more than the counted number).")
    rt.add_argument("--no-mains", action="store_true", help="Leave old main .snap.db files alone; sweep only orphan sidecars.")
    rt.add_argument("--cap", type=int, default=100_000, help="Most candidates deleted without --allow-over-cap (default 100000).")
    rt.add_argument(
        "--dir", action="append", metavar="PATH",
        help="Directory to sweep (repeatable). Default: the data directory and <data dir>/db-backup/.pending.",
    )
    args = p.parse_args(argv)

    if args.cmd == "reclaim-temps":
        return _reclaim_cli(args)
    if args.cmd == "dump":
        return _dump_cli(args.src_db, args.out_sql)
    elif args.cmd == "rebuild-fts":
        return _rebuild_fts_cli(args.db)
    elif args.cmd == "verify":
        return _verify_cli(args.src_db)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
