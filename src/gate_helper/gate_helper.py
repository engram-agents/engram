#!/usr/bin/env python3
"""The gate helper (baton board, slice 4): one process per connection.

systemd starts this program once per accepted connection on a unix socket
(`Accept=yes`) and hands it the connection as file descriptor 0. It reads ONE request
line, answers ONE reply line on that same socket, and exits. It alone holds the
read-only GitHub token; the world engine decides nothing about GitHub itself.

It loads the shared gate module (`baton_gate.py`) from its own pinned bytes (sha256 given
by the unit) and answers one of six operations from it: classify, advance, recheck,
review_ci, anchor_check, terminal. What each one needs (token, login map, lock, the
id-to-anchor binding, the word of its yes) is a row of one table, not a step written six
times. It writes nothing anywhere except the single-flight lock file and the one journal
line on standard error.

Standard library only; it must run under `python3 -I`.

The order of the work is fixed (spec section 5) and each step below says which one it is.
The security rules are the point of this program:

  * the peer's uid is read before anything else is read (step 1);
  * the environment is cleared, so no ambient login, home or config is used (step 2);
  * the request is read under one total time limit and validated whole (step 3);
  * one check per (operation, baton) at a time, never waiting (step 4);
  * the gate module runs from the bytes that were hashed, never re-opened (step 5);
  * the names this program calls must exist in that module (step 6);
  * the PATH directory and `gh` are checked for trust before the token is even read (7);
  * any exception gives a fixed text; the token is scrubbed from the reply and the log (8, 9).

Nothing is ever printed on standard output: with the shipped unit it goes to the journal
and the client gets nothing, which is the point (a stray print cannot corrupt a reply).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import struct
import sys
import time
import types
import unicodedata
from typing import Callable, NamedTuple, Optional

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 16 * 1024
MAX_REPLY_BYTES = 32 * 1024
READ_SECONDS = 5.0           # one limit over the whole read, not per recv
SEND_SECONDS = 10.0
MAX_TEXT_CHARS = 2000
MAX_GATE_BYTES = 1024 * 1024
MAX_TOKEN_BYTES = 4096
MAX_PARTICIPANTS = 32
MAX_BATON_ID_CHARS = 128

FIXED_ERROR = "the gate helper could not complete the check"
BUSY_TEXT = "a check for this baton is already running"

# Names the helper itself calls on the loaded gate module (its own skew list). One missing
# refuses every operation, `classify` included: the module is the point of the call.
GATE_NAMES = ("_is_pr_baton", "_is_maintainer_flip", "PoolSentinelUnresolved", "advance_gate",
              "configure_service_github_identity", "_parse_github_anchor", "_load_login_map",
              "LoginMapError", "_anchor_id_binding_refusal", "_pr_ci_state", "_pr_identity",
              "pr_author_refusal", "pr_terminal_state")

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_BATON_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9][A-Za-z0-9_-]*")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# The world's own status and phase words for `advance` (amendment 1).
ADVANCE_STATUSES = frozenset({"open", "in_progress", "review"})
ADVANCE_PHASES = frozenset({"fairy", "peer"})
CI_STATES = frozenset({"green", "red", "pending", "unknown"})
TERMINAL_STATES = frozenset({"merged", "closed", "open"})
MAX_CLASSIFY_GITHUB_CHARS = 200

# Secrets scrubbed from every logged line and from the reply (step 9).
_SECRETS: list = []


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

class Refusal(Exception):
    """A final answer that is not a yes. 503 is verdict `error`; the rest are `refuse`."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Yes(Exception):
    """The operation's yes. The reply function turns it into the row's yes-word."""

    def __init__(self, result: dict):
        super().__init__("yes")
        self.result = result


class _ArgError(Exception):
    pass


class _RepeatedKey(ValueError):
    pass


class Context:
    """What a reply may echo: set only once the request has been validated that far."""

    def __init__(self) -> None:
        self.op: Optional[str] = None
        self.baton_id: Optional[str] = None
        self.request: Optional[dict] = None
        self.args = None
        self.gate = None
        self.login_map = None
        self.empty_dir = ""
        self.started = time.monotonic()
        self.lock_fd = None


# ---------------------------------------------------------------------------
# Logging (fixed texts only; the token is scrubbed from every line)
# ---------------------------------------------------------------------------

def _scrub(text: str) -> str:
    for secret in _SECRETS:
        if secret:
            text = text.replace(secret, "***")
    return text


def _log(text: str) -> None:
    try:
        sys.stderr.write(_scrub(text) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 -- a broken log must not change the answer
        pass


# ---------------------------------------------------------------------------
# Cleaning (every string in the reply, at any depth)
# ---------------------------------------------------------------------------

_SPACE_CHARS = {"\n": " ", "\r": " ", "\t": " "}
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _remove_chars(text: str) -> str:
    """The removal step of the cleaning rule, with no cut: newline, carriage return and tab
    become one space; every other character of category Cc, Cf, Cs, Zl or Zp is removed (this
    covers the direction marks, zero-width and soft-hyphen characters that can disguise text)."""
    out = []
    for ch in text:
        if ch in _SPACE_CHARS:
            out.append(_SPACE_CHARS[ch])
        elif unicodedata.category(ch) not in _REMOVED_CATEGORIES:
            out.append(ch)
    return "".join(out)


def _clean_text(text: str) -> str:
    """The cleaning rule for every string in the reply (amendment 3): the removal step, then
    the cut. Text that came from GitHub is shown as data."""
    return _remove_chars(text)[:MAX_TEXT_CHARS]


def _carries_secret(value) -> bool:
    """True when any string anywhere in `value` (a value at any depth, or a dict key), after the
    removal step and BEFORE the cut, holds a secret. The cut would otherwise hide a secret that
    straddles it or lies past it, and the check on the encoded reply could not see it."""
    if isinstance(value, str):
        return any(s and (s in value or s in _remove_chars(value)) for s in _SECRETS)
    if isinstance(value, dict):
        return any(_carries_secret(str(k)) or _carries_secret(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_carries_secret(v) for v in value)
    return False


def _clean_any(value):
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, dict):
        return {_clean_text(str(k)): _clean_any(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_any(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Trust checks on the filesystem (owner and mode, on the OPEN fd, no symlinks)
# ---------------------------------------------------------------------------

class TrustError(Exception):
    pass


def _check_stat(st, owner_uid: int, label: str, *, want_dir: bool) -> None:
    if want_dir and not stat.S_ISDIR(st.st_mode):
        raise TrustError(f"{label} is not a directory")
    if not want_dir and not stat.S_ISREG(st.st_mode):
        raise TrustError(f"{label} is not a regular file")
    if st.st_uid != owner_uid:
        raise TrustError(f"{label} is not owned by the trusted owner")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise TrustError(f"{label} is group- or world-writable")


def open_trusted_dir(path: str, owner_uid: int, anchor: str) -> int:
    """Walk `path` from the trust anchor (production: `/`), opening every component with
    O_NOFOLLOW and checking owner and mode on the open fd. Returns the fd of the last
    directory. Components at or above a non-root anchor are not checked (a test seam only:
    the anchor defaults to `/`). Raises TrustError naming the failing component."""
    anchor = os.path.normpath(anchor)
    if not (os.path.isabs(path) and os.path.normpath(path) == path):
        raise TrustError(f"{path!r} is not an absolute normalized path")
    prefix = anchor if anchor == "/" else anchor + "/"
    if not path.startswith(prefix) and path != anchor:
        raise TrustError(f"{path!r} is not under the trust anchor")
    comps = [c for c in path[len(prefix):].split("/") if c] if path != anchor else []
    cloexec = getattr(os, "O_CLOEXEC", 0)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    try:
        cur = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | cloexec)
    except OSError as exc:
        raise TrustError(f"cannot open the trust anchor: {exc.strerror}")
    try:
        walked = anchor
        if anchor == "/":
            _check_stat(os.fstat(cur), owner_uid, "/", want_dir=True)
        for comp in comps:
            walked = walked.rstrip("/") + "/" + comp
            try:
                nxt = os.open(comp, flags, dir_fd=cur)
            except OSError as exc:
                raise TrustError(f"cannot open {walked}: {exc.strerror} (symlinks are refused)")
            os.close(cur)
            cur = nxt
            _check_stat(os.fstat(cur), owner_uid, walked, want_dir=True)
        result, cur = cur, -1
        return result
    finally:
        if cur >= 0:
            os.close(cur)


# ---------------------------------------------------------------------------
# Step 1: the peer
# ---------------------------------------------------------------------------

def peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


# ---------------------------------------------------------------------------
# Step 2: the environment and the pool marker
# ---------------------------------------------------------------------------

def pool_marker_problem(marker: str) -> Optional[str]:
    """None when the marker is a text no agent can be named (C5). The gate lets the marker
    skip the participant check, so it must never equal a name the world can use."""
    if not marker:
        return "is empty"
    if _NAME_RE.fullmatch(marker):
        return "could be an agent's name"
    if any(ch in ",[]" for ch in marker) or any(ch.isspace() for ch in marker):
        return "holds a space, comma or bracket"
    if marker != marker.lower():
        return "holds an upper-case letter"
    if not marker.isprintable():
        return "holds a control character"
    return None


def reset_environment(path_dir: str, empty_dir: str, marker: str) -> None:
    """Clear everything, then set only what the gate needs. The pool marker comes from
    BATON_POOL_SENTINEL because the gate reads config.json under ENGRAM_HOME first, and
    that directory is the helper's own empty one: no home directory is ever consulted."""
    os.environ.clear()
    os.environ["PATH"] = path_dir
    os.environ["ENGRAM_HOME"] = empty_dir
    os.environ["BATON_POOL_SENTINEL"] = marker


# ---------------------------------------------------------------------------
# Step 3: read and validate the request
# ---------------------------------------------------------------------------

def read_request_line(sock: socket.socket) -> bytes:
    """One line, under ONE total time limit (a limit per recv can be held open by a slow sender)."""
    deadline = time.monotonic() + READ_SECONDS
    buf = b""
    while True:
        i = buf.find(b"\n")
        if i >= 0:
            if i > MAX_REQUEST_BYTES:
                raise Refusal(422, "request is too large")
            return buf[:i]
        if len(buf) > MAX_REQUEST_BYTES:
            raise Refusal(422, "request is too large")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refusal(422, "request timed out")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            raise Refusal(422, "request timed out")
        if not chunk:
            raise Refusal(422, "request is not one complete line")
        buf += chunk


def _no_repeats(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _RepeatedKey("repeated key")
    return dict(pairs)


def _reject_constant(name):
    raise ValueError("not JSON: " + name)


def parse_request(line: bytes):
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        raise Refusal(422, "request is not UTF-8")
    try:
        return json.loads(text, object_pairs_hook=_no_repeats, parse_constant=_reject_constant)
    except _RepeatedKey:
        raise Refusal(422, "request has a repeated key")
    except (ValueError, RecursionError):
        raise Refusal(422, "request is not valid JSON")


def _plain_name(value, what: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise Refusal(422, f"{what} must be a string")
    if value == "" and allow_empty:
        return value
    if not _NAME_RE.fullmatch(value):
        raise Refusal(422, f"{what} is not a plain agent name")
    return value


TOP_KEYS_WITH_TO = frozenset({"v", "op", "baton_id", "to", "fields"})
TOP_KEYS_NO_TO = frozenset({"v", "op", "baton_id", "fields"})
ADVANCE_FIELD_KEYS = frozenset({"github", "status", "phase", "turn", "colleague", "author", "participants"})
CLASSIFY_FIELD_KEYS = frozenset({"github", "turn", "colleague", "author"})
ANCHOR_CHECK_FIELD_KEYS = frozenset({"github", "participants", "colleague"})
GITHUB_ONLY_FIELD_KEYS = frozenset({"github"})


def _fields_of(req: dict, keys: frozenset) -> dict:
    """The `fields` object, with exactly the keys of the operation (no more, no fewer)."""
    fields = req["fields"]
    if not isinstance(fields, dict) or set(fields) != keys:
        raise Refusal(422, "fields has an unknown or missing key")
    return fields


def _check_participants(parts) -> None:
    if not isinstance(parts, list):
        raise Refusal(422, "participants must be a list")
    if len(parts) > MAX_PARTICIPANTS:
        raise Refusal(422, f"too many participants (at most {MAX_PARTICIPANTS})")
    for entry in parts:
        if not (isinstance(entry, str) and _NAME_RE.fullmatch(entry)):
            raise Refusal(422, "a participant is not a plain agent name")


def _check_github_is_text(fields: dict) -> None:
    if not isinstance(fields["github"], str):
        raise Refusal(422, "github must be a string")


def _advance_phase_rule(phase: str) -> None:
    if phase == "merge":
        raise Refusal(409, "phase merge is not checked here: use recheck")
    if phase not in ADVANCE_PHASES:
        raise Refusal(422, "phase must be fairy or peer")


def _recheck_phase_rule(phase: str) -> None:
    if phase != "merge":
        raise Refusal(409, "phase must be merge: use advance")


def _validate_strict_gate(req: dict, phase_rule: Callable) -> None:
    """Section 4 points 2-4 for the two operations that run the shared gate. They differ in
    one thing only: the phases they accept. The pool marker is never a name."""
    fields = _fields_of(req, ADVANCE_FIELD_KEYS)
    _plain_name(req["to"], "to")
    for key in ("github", "status", "phase"):
        if not isinstance(fields[key], str):
            raise Refusal(422, f"{key} must be a string")
    _plain_name(fields["turn"], "turn")
    _plain_name(fields["author"], "author")
    _plain_name(fields["colleague"], "colleague", allow_empty=True)
    _check_participants(fields["participants"])
    if fields["status"] not in ADVANCE_STATUSES:
        raise Refusal(409, "status is not one of open, in_progress, review")
    phase_rule(fields["phase"])


def validate_advance(req: dict) -> None:
    _validate_strict_gate(req, _advance_phase_rule)


def validate_recheck(req: dict) -> None:
    _validate_strict_gate(req, _recheck_phase_rule)


def validate_classify(req: dict) -> None:
    """`classify` is asked about EVERY baton, bunches too: `github` may be a bunch anchor, an
    unqualified `pr/<N>` or empty, so only its size and characters are checked here; the
    qualified-anchor rule belongs to the five operations that read GitHub."""
    fields = _fields_of(req, CLASSIFY_FIELD_KEYS)
    _plain_name(req["to"], "to")
    _check_github_is_text(fields)
    github = fields["github"]
    if len(github) > MAX_CLASSIFY_GITHUB_CHARS or not all(0x20 <= ord(ch) <= 0x7E for ch in github):
        raise Refusal(422, "github is too long or not printable ASCII")
    for key in ("turn", "colleague", "author"):
        _plain_name(fields[key], key, allow_empty=True)


def validate_github_only(req: dict) -> None:
    _check_github_is_text(_fields_of(req, GITHUB_ONLY_FIELD_KEYS))


def validate_anchor_check(req: dict) -> None:
    fields = _fields_of(req, ANCHOR_CHECK_FIELD_KEYS)
    _check_github_is_text(fields)
    _plain_name(fields["colleague"], "colleague", allow_empty=True)
    _check_participants(fields["participants"])


def validate_request(req, ctx: "Context"):
    """Returns the operation's row. Raises Refusal. As soon as the operation is a known one
    and the baton id passes the id rule, they are put on the context, before any other check
    can refuse: a reply with a wrong or missing `op` or `baton_id` is no answer to the engine,
    so a refusal it must act on (a 409 and its reason) has to name both (amendment 4, point 1)."""
    if not isinstance(req, dict):
        raise Refusal(422, "request is not a JSON object")
    op = req.get("op")
    row = OPERATIONS.get(op) if isinstance(op, str) else None
    if row is not None:
        ctx.op = op
    baton_id = req.get("baton_id")
    if (isinstance(baton_id, str) and len(baton_id) <= MAX_BATON_ID_CHARS
            and _BATON_ID_RE.fullmatch(baton_id)):
        ctx.baton_id = baton_id
    if row is None:
        # One text for a name that is not in the closed list, whatever the name.
        raise Refusal(422, "unknown operation")
    if set(req) != row.keys:
        raise Refusal(422, "request has an unknown or missing key")
    version = req["v"]
    if isinstance(version, bool) or version != PROTOCOL_VERSION or not isinstance(version, int):
        raise Refusal(422, "unsupported protocol version")
    if ctx.baton_id is None:
        raise Refusal(422, "baton_id breaks the baton id rule")
    row.validate(req)
    return row


# ---------------------------------------------------------------------------
# Step 4: the single-flight lock (never waits; the kernel drops it with the process)
# ---------------------------------------------------------------------------

def take_lock(lock_dir: str, op: str, baton_id: str) -> int:
    name = hashlib.sha256(f"{op}\0{baton_id}".encode("utf-8")).hexdigest()
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dfd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec)
    try:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | cloexec, 0o600, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Refusal(409, BUSY_TEXT)
    return fd


# ---------------------------------------------------------------------------
# Step 5 and 6: load the gate module from the hashed bytes, check the names
# ---------------------------------------------------------------------------

def load_gate_module(args, ctx: Context):
    digest = args.gate_sha256 or ""
    if not _DIGEST_RE.fullmatch(digest):
        raise Refusal(503, "gate module digest is missing or not 64 lower-case hex characters")
    path = args.gate_module
    if not os.path.isabs(path) or not os.path.basename(path):
        raise Refusal(503, "gate module path is not absolute")
    # C3: the ownership walk runs on the resolved parent of the ACTUAL argument, up to the
    # root, and that directory must be the one holding this running program. No path is
    # written into the code. O_NOFOLLOW does not catch a hard link; the owner does.
    install = os.path.realpath(os.path.dirname(path))
    if install != os.path.dirname(os.path.realpath(__file__)):
        raise Refusal(503, "install directory is not trusted: the gate module is not in the "
                           "directory of the running helper program")
    try:
        dfd = open_trusted_dir(install, args.test_only_install_owner_uid, args.test_only_trust_anchor)
    except TrustError as exc:
        raise Refusal(503, f"install directory is not trusted: {exc}")
    try:
        efd = open_trusted_dir(ctx.empty_dir, args.test_only_install_owner_uid, args.test_only_trust_anchor)
    except TrustError as exc:
        raise Refusal(503, f"install directory is not trusted: {exc}")
    os.close(efd)
    # Open once, check on the open fd, read once, hash THOSE bytes, run THOSE bytes.
    cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.path.basename(path), os.O_RDONLY | os.O_NOFOLLOW | cloexec, dir_fd=dfd)
    except OSError as exc:
        raise Refusal(503, f"gate module could not be opened safely: {exc.strerror}")
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        try:
            _check_stat(st, args.test_only_install_owner_uid, "gate module", want_dir=False)
        except TrustError as exc:
            raise Refusal(503, f"gate module could not be opened safely: {exc}")
        if st.st_size > MAX_GATE_BYTES:
            raise Refusal(503, "gate module could not be opened safely: too large")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_GATE_BYTES:
                raise Refusal(503, "gate module could not be opened safely: too large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if hashlib.sha256(data).hexdigest() != digest:
        raise Refusal(503, "gate module digest does not match the pinned digest")
    module = types.ModuleType("baton_gate")
    module.__file__ = path
    exec(compile(data, path, "exec", dont_inherit=True), module.__dict__)  # noqa: S102 -- the pinned bytes
    for name in GATE_NAMES:
        if not callable(getattr(module, name, None)):
            raise Refusal(503, f"gate module lacks {name}")
    return module


# ---------------------------------------------------------------------------
# Step 7: PATH trust and the token
# ---------------------------------------------------------------------------

def check_path_and_gh(args) -> None:
    owner = args.test_only_path_owner_uid
    try:
        dfd = open_trusted_dir(args.path_dir, owner, args.test_only_trust_anchor)
    except TrustError as exc:
        raise Refusal(503, f"PATH directory is not trusted: {exc}")
    try:
        try:
            fd = os.open("gh", os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=dfd)
        except OSError as exc:
            raise Refusal(503, f"gh file is missing or is a symlink: {exc.strerror}")
        try:
            try:
                _check_stat(os.fstat(fd), owner, "gh file", want_dir=False)
            except TrustError as exc:
                raise Refusal(503, f"gh file is not trusted: {exc}")
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def read_token(credentials_dir: Optional[str]) -> str:
    if not credentials_dir:
        return ""
    try:
        fd = os.open(os.path.join(credentials_dir, "gh-token"),
                     os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return ""
    try:
        data = os.read(fd, MAX_TOKEN_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_TOKEN_BYTES:
        return ""
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return ""


def prepare_token(args, ctx: Context, credentials_dir: Optional[str]) -> None:
    check_path_and_gh(args)
    token = read_token(credentials_dir)
    if token:
        _SECRETS.append(token)
    # The token goes to the module in an explicit mapping; it is never in os.environ.
    ok = ctx.gate.configure_service_github_identity(environ={"GH_TOKEN": token}, config_dir=ctx.empty_dir)
    if not ok:
        raise Refusal(503, "no usable GitHub token for the gate helper")


# ---------------------------------------------------------------------------
# Step 8: the operations
# ---------------------------------------------------------------------------

def precheck_none(req: dict, ctx: Context) -> None:
    """For `classify`, which takes any anchor."""


def precheck_anchor_form(req: dict, ctx: Context) -> None:
    """After the names are checked, before any token or GitHub use: the world has no
    default repository, so the anchor must be `pr/<owner>/<repo>/<N>` (spec section 4 point 5).
    One check for every operation that reads GitHub (amendment 4, point 3). It needs the gate's
    own anchor parser, which is why it runs after the module is loaded and before step 7."""
    anchor = req["fields"]["github"].strip().lower()
    parsed = ctx.gate._parse_github_anchor(anchor)
    if parsed is not None and parsed[0] == "pr" and parsed[1] is None:
        raise Refusal(422, "the github anchor is unqualified; use pr/<owner>/<repo>/<N>")
    if parsed is None or parsed[0] != "pr":
        raise Refusal(422, "the github anchor is not pr/<owner>/<repo>/<N>")


def _qualified_anchor(req: dict, ctx: Context) -> tuple:
    """(repo, number) of an anchor that `precheck_anchor_form` has already accepted."""
    parsed = ctx.gate._parse_github_anchor(req["fields"]["github"].strip().lower())
    return parsed[1], parsed[2]


def bind_anchor(req: dict, ctx: Context, map_cfg: dict) -> None:
    """The id-to-anchor binding (number AND repository) against the login map, before any
    GitHub call, for the rows that ask for it. A binding failure is a refusal (422); a map
    that does not load is an error (503). `advance` and `recheck` do this inside the gate."""
    repo, number = _qualified_anchor(req, ctx)
    try:
        login_map = ctx.gate._load_login_map(
            map_cfg["path"], extra_trusted_uids=map_cfg["admin_uids"], trust_anchor=map_cfg["trust_anchor"])
    except ctx.gate.LoginMapError:
        raise Refusal(503, "the baton login map could not be loaded")
    refusal = ctx.gate._anchor_id_binding_refusal(
        ctx.baton_id, repo, number, getattr(login_map, "repos", None))
    if refusal is not None:
        raise Refusal(422, refusal)
    ctx.login_map = login_map


_OFF_TEXTS = {"detail": "GitHub integration is off", "warning": "GitHub integration is off",
              "log_note": "GitHub integration is off"}
_TICKET_KEYS = ("anchor", "colleague", "pr", "repo", "ci", "approval", "warnings")


def _log_gate_warning(ctx: Context) -> None:
    """The gate's `warn` callable: one journal line of fixed text. Nothing the gate or GitHub
    said goes into it; the same warning text is in the reply's `warnings`, cleaned."""
    _log(f"gate-helper: op={ctx.op} baton={ctx.baton_id} gate warning, see the reply's warnings")


def _run_strict_gate(req: dict, ctx: Context, map_cfg: Optional[dict], gate_phase: str) -> None:
    """The shared peer-to-merge gate, for `advance` and `recheck` alike. `gate_phase` is the
    phase the GATE is handed; it is the only thing the two operations differ in here."""
    f = req["fields"]
    fields = {
        "github": f["github"], "status": f["status"], "phase": gate_phase, "turn": f["turn"],
        "colleague": f["colleague"], "author": f["author"],
        # The gate takes participants as one string and splits it on commas and brackets;
        # every entry was checked to be a plain name, so this join cannot make two people of one.
        "participants": ",".join(f["participants"]),
    }
    refusal, ticket = ctx.gate.advance_gate(
        req["baton_id"], fields, "", req["to"], map_cfg,
        github_off=False, off_texts=_OFF_TEXTS, warn=lambda *a, **k: _log_gate_warning(ctx))
    if refusal is not None:
        if not (isinstance(refusal, tuple) and len(refusal) == 2 and isinstance(refusal[0], str)
                and refusal[1] in (409, 422)):
            raise Refusal(503, FIXED_ERROR)
        raise Refusal(refusal[1], refusal[0])
    if not isinstance(ticket, dict):
        raise Refusal(503, FIXED_ERROR)
    if ticket.get("noop"):
        raise Refusal(503, "the gate returned a noop ticket, which this helper does not answer")
    if any(k not in ticket for k in _TICKET_KEYS):
        raise Refusal(503, FIXED_ERROR)
    raise Yes({k: ticket[k] for k in _TICKET_KEYS})


def run_advance(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    _run_strict_gate(req, ctx, map_cfg, req["fields"]["phase"])


def run_recheck(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    # The baton is already at merge: handed that phase the gate would say "already at merge"
    # having checked nothing. The helper, not the engine, hands it `peer` so the strict check runs.
    _run_strict_gate(req, ctx, map_cfg, "peer")


def run_classify(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    f = req["fields"]
    try:
        is_pr = ctx.gate._is_pr_baton(ctx.baton_id, {"github": f["github"]})
        is_merge_seat = ctx.gate._is_maintainer_flip(req["to"], f["turn"], f["colleague"], f["author"])
    except ctx.gate.PoolSentinelUnresolved:
        # Never "false": an unresolved marker is no answer, and the engine keeps its own rule.
        raise Refusal(503, "the pool marker could not be resolved")
    if not (isinstance(is_pr, bool) and isinstance(is_merge_seat, bool)):
        raise Refusal(503, FIXED_ERROR)
    raise Yes({"is_pr": is_pr, "is_merge_seat": is_merge_seat})


def run_review_ci(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    repo, number = _qualified_anchor(req, ctx)
    got = ctx.gate._pr_ci_state(number, repo)
    if not (isinstance(got, tuple) and len(got) == 2):
        raise Refusal(503, FIXED_ERROR)
    state, detail = got
    if not (isinstance(state, str) and state in CI_STATES and isinstance(detail, str)):
        raise Refusal(503, FIXED_ERROR)
    raise Yes({"ci": {"state": state, "detail": detail}})


def run_anchor_check(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    repo, number = _qualified_anchor(req, ctx)
    got = ctx.gate._pr_identity(number, repo)
    if not (isinstance(got, tuple) and len(got) == 2):
        raise Refusal(503, FIXED_ERROR)
    state, detail = got
    if state == "absent":
        raise Refusal(422, f"PR {repo}#{number} does not exist on GitHub, so no baton can be anchored to it")
    if state != "exists" or not isinstance(detail, str):
        raise Refusal(503, "the PR could not be read from GitHub")
    f = req["fields"]
    # The author check is the gate's own function, shared with the forum: no second copy here.
    refusal = ctx.gate.pr_author_refusal(repo, number, detail, f["participants"], f["colleague"], ctx.login_map)
    if refusal is not None:
        raise Refusal(422, refusal)
    raise Yes({"pr": number, "repo": repo, "author_login": detail})


def run_terminal(req: dict, ctx: Context, map_cfg: Optional[dict]) -> None:
    repo, number = _qualified_anchor(req, ctx)
    state = ctx.gate.pr_terminal_state(number, repo)
    if state not in TERMINAL_STATES:
        # "unknown" (or anything else) is never an answer: the PR's state was not read.
        raise Refusal(503, "the PR state could not be read from GitHub")
    raise Yes({"state": state})


class Operation(NamedTuple):
    """One row of the closed table. What an operation needs is a property of its row,
    not a fixed step: a row may run without a token, a map or the lock."""
    keys: frozenset          # the request's top-level keys; `to` is in them or it is not
    yes_word: str            # the reply word for this operation's yes
    takes_lock: bool
    needs_token: bool
    needs_map: bool
    needs_binding: bool      # the id-to-anchor binding before GitHub (else the gate does it)
    validate: Callable       # step 3, request shape
    precheck: Callable       # after step 6, before step 7
    run: Callable            # step 8; raises Yes or Refusal


OPERATIONS = {
    "classify": Operation(
        keys=TOP_KEYS_WITH_TO, yes_word="answer", takes_lock=False, needs_token=False, needs_map=False,
        needs_binding=False, validate=validate_classify, precheck=precheck_none, run=run_classify),
    "advance": Operation(
        keys=TOP_KEYS_WITH_TO, yes_word="pass", takes_lock=True, needs_token=True, needs_map=True,
        needs_binding=False, validate=validate_advance, precheck=precheck_anchor_form, run=run_advance),
    "recheck": Operation(
        keys=TOP_KEYS_WITH_TO, yes_word="pass", takes_lock=True, needs_token=True, needs_map=True,
        needs_binding=False, validate=validate_recheck, precheck=precheck_anchor_form, run=run_recheck),
    "review_ci": Operation(
        keys=TOP_KEYS_NO_TO, yes_word="answer", takes_lock=True, needs_token=True, needs_map=True,
        needs_binding=True, validate=validate_github_only, precheck=precheck_anchor_form, run=run_review_ci),
    "anchor_check": Operation(
        keys=TOP_KEYS_NO_TO, yes_word="pass", takes_lock=True, needs_token=True, needs_map=True,
        needs_binding=True, validate=validate_anchor_check, precheck=precheck_anchor_form,
        run=run_anchor_check),
    "terminal": Operation(
        keys=TOP_KEYS_NO_TO, yes_word="answer", takes_lock=True, needs_token=True, needs_map=True,
        needs_binding=True, validate=validate_github_only, precheck=precheck_anchor_form, run=run_terminal),
}


# ---------------------------------------------------------------------------
# Step 9: the reply
# ---------------------------------------------------------------------------

def _encode_reply(ctx: Context, verdict: str, code: int, message: str, result: dict) -> bytes:
    reply = {"v": PROTOCOL_VERSION, "op": ctx.op, "baton_id": ctx.baton_id,
             "verdict": verdict, "code": code, "message": message, "result": result}
    return (json.dumps(_clean_any(reply), ensure_ascii=True) + "\n").encode("ascii")


def build_reply(ctx: Context, outcome: Exception) -> tuple:
    """Returns (bytes, verdict, code). Takes the yes-word from the operation's row."""
    if isinstance(outcome, Yes):
        verdict, code, message, result = OPERATIONS[ctx.op].yes_word, 200, "", outcome.result
    elif isinstance(outcome, Refusal):
        verdict = "error" if outcome.code == 503 else "refuse"
        verdict, code, message, result = verdict, outcome.code, outcome.message, {}
    else:
        verdict, code, message, result = "error", 503, FIXED_ERROR, {}
    if _carries_secret([message, result]):  # every string, before the cut (a secret past it is a leak too)
        verdict, code, message, result = "error", 503, FIXED_ERROR, {}
    data = _encode_reply(ctx, verdict, code, message, result)
    text = data.decode("ascii")
    leaked = any(s and (s in text or json.dumps(s)[1:-1] in text) for s in _SECRETS)
    if leaked or len(data) > MAX_REPLY_BYTES:
        verdict, code = "error", 503
        data = _encode_reply(ctx, verdict, code, FIXED_ERROR, {})
    return data, verdict, code


def send_reply(sock: socket.socket, ctx: Context, outcome: Exception) -> None:
    data, verdict, code = build_reply(ctx, outcome)
    ms = int((time.monotonic() - ctx.started) * 1000)
    # One journal line: no token, no message text.
    _log(f"gate-helper: op={ctx.op or '-'} baton={ctx.baton_id or '-'} verdict={verdict} code={code} ms={ms}")
    try:
        sock.settimeout(SEND_SECONDS)
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# The whole program
# ---------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never print usage or exit from inside the handler
        raise _ArgError(message)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(add_help=False, allow_abbrev=False)
    p.add_argument("--engine-uid", type=int, required=True)
    p.add_argument("--gate-module", required=True)
    p.add_argument("--gate-sha256", default="")
    p.add_argument("--path-dir", required=True)
    p.add_argument("--login-map", required=True)
    p.add_argument("--login-map-admin-uid", type=int, action="append", default=[])
    p.add_argument("--pool-marker", required=True)
    p.add_argument("--lock-dir", required=True)
    # Test-only seams. Defaults are root and `/`. The unit never carries them (cell U).
    p.add_argument("--test-only-path-owner-uid", type=int, default=0)
    p.add_argument("--test-only-install-owner-uid", type=int, default=0)
    p.add_argument("--test-only-trust-anchor", default="/")
    return p


def serve(sock: socket.socket, args, ctx: Context, credentials_dir: Optional[str]) -> None:
    """Steps 1-8. Raises Yes or Refusal; anything else is an error answered with fixed text."""
    # 1. the peer, before anything is read
    if peer_uid(sock) != args.engine_uid:
        raise Refusal(403, "peer is not the configured engine account")
    # 2. environment, pool marker, the empty directory
    problem = pool_marker_problem(args.pool_marker)
    ctx.empty_dir = os.path.join(os.path.realpath(os.path.dirname(args.gate_module)), "empty")
    reset_environment(args.path_dir, ctx.empty_dir, args.pool_marker)
    if problem is not None:
        raise Refusal(503, f"pool marker is not usable: it {problem}")
    try:
        if os.listdir(ctx.empty_dir):
            raise OSError("not empty")
    except OSError:
        raise Refusal(503, "the gate helper's empty directory is missing or not empty")
    # 3. read and validate
    request = parse_request(read_request_line(sock))
    row = validate_request(request, ctx)
    ctx.request = request
    # 4. the lock
    if row.takes_lock:
        ctx.lock_fd = take_lock(args.lock_dir, ctx.op, ctx.baton_id)
    # 5 and 6. the pinned module and its names
    ctx.gate = load_gate_module(args, ctx)
    row.precheck(request, ctx)
    # 7. PATH trust, then the token
    if row.needs_token:
        prepare_token(args, ctx, credentials_dir)
    # 8. the operation (its id-to-anchor binding first, when its row asks for one)
    map_cfg = None
    if row.needs_map:
        map_cfg = {"path": args.login_map, "admin_uids": list(args.login_map_admin_uid),
                   "trust_anchor": args.test_only_trust_anchor}
    if row.needs_binding:
        bind_anchor(request, ctx, map_cfg)
    row.run(request, ctx, map_cfg)
    raise Refusal(503, FIXED_ERROR)  # a run that neither says yes nor refuses is an error


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except _ArgError:
        _log("gate-helper: bad arguments")
        return 2
    credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")  # saved before step 2 clears it
    ctx = Context()
    ctx.args = args
    try:
        # The reply goes to THIS socket; fd 0 is then pointed at /dev/null so a child
        # (gh) never holds the connection open.
        sock = socket.socket(fileno=os.dup(0))
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
    except Exception:  # noqa: BLE001
        _log("gate-helper: no usable connection on standard input")
        return 1
    try:
        try:
            serve(sock, args, ctx, credentials_dir)
            outcome: Exception = Refusal(503, FIXED_ERROR)
        except (Yes, Refusal) as done:
            outcome = done
        except (Exception, SystemExit):  # noqa: BLE001 -- fixed text, never the exception's own
            outcome = Refusal(503, FIXED_ERROR)
        send_reply(sock, ctx, outcome)
    except Exception:  # noqa: BLE001
        _log("gate-helper: internal error")
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
