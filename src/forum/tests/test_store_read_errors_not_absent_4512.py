"""#4512: in the file store, "I cannot read it" must not be treated as "it is not there".

Contract (stated first, asserted here):
- R1: ``read_dm_thread`` on a thread file that exists but cannot be read raises
  the read error; it does not return ``[]`` (an empty thread that reads as "no
  messages").
- R2: ``append_dm`` into a thread file that exists but cannot be read raises the
  read error and leaves the file's bytes unchanged; it does not replace the
  thread with a fresh header plus one message (silent data loss).
- R3: a thread that does not exist yet is still "no thread": ``read_dm_thread``
  returns ``[]`` and ``append_dm`` creates it. Narrowing the handler must not
  turn the normal first-message path into an error.
- F1: the wake feed over every thread (``build_updates``) skips a thread that
  cannot be read and still serves the others. Since R1 the store raises there,
  so the feed must catch it: one unreadable thread must not fail every seat's
  ``/api/updates``.
- S1: every ``except OSError`` handler in ``store_file.py`` carries a written
  verdict below, keyed by its enclosing function. A new broad handler, or one
  that moves, reddens the sweep the day it lands; a sweep that finds none fails.

R1 and R2 make the read fail three ways: a real ``chmod 000`` (skipped as root,
where the mode does not stop the read), and an ``EACCES`` and an ``EIO`` injected
at the read core, so the permission case does not depend on the uid running
them.
"""

import ast
import errno
import os
from pathlib import Path

import pytest

from forum.coordination import FileStore
from forum.coordination import store_file


def _thread_file(store):
    files = list(store.dm_dir.glob("*.md"))
    assert len(files) == 1, files
    return files[0]


def _seeded(tmp_path):
    store = FileStore(tmp_path)
    store.append_dm("ariadne", "sol", "first", seq=1, ts="2026-12-14T00:00:00Z")
    return store, _thread_file(store)


_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def _make_unreadable(how, path, monkeypatch):
    """Make reads of ``path`` fail. Returns the exception type a read raises."""
    if how == "chmod":
        if _IS_ROOT:
            pytest.skip("root reads a mode-000 file; the EIO case covers root")
        os.chmod(path, 0)
        return PermissionError
    real = store_file._read_store_file_text
    if how == "eacces":
        # OSError(EACCES, ...) constructs a PermissionError.
        err, exc_type = OSError(errno.EACCES, "Permission denied", str(path)), PermissionError
    else:
        err, exc_type = OSError(errno.EIO, "Input/output error", str(path)), OSError

    def _fail(p, *args, **kwargs):
        if Path(p) == path:
            raise err
        return real(p, *args, **kwargs)

    monkeypatch.setattr(store_file, "_read_store_file_text", _fail)
    return exc_type


@pytest.mark.parametrize("how", ["chmod", "eacces", "eio"])
def test_r1_unreadable_thread_raises_instead_of_reading_empty(tmp_path, monkeypatch, how):
    store, path = _seeded(tmp_path)
    exc_type = _make_unreadable(how, path, monkeypatch)
    try:
        with pytest.raises(exc_type):
            store.read_dm_thread("ariadne", "sol")
    finally:
        os.chmod(path, 0o600)


@pytest.mark.parametrize("how", ["chmod", "eacces", "eio"])
def test_r2_append_into_unreadable_thread_raises_and_keeps_the_bytes(tmp_path, monkeypatch, how):
    store, path = _seeded(tmp_path)
    before = path.read_bytes()
    exc_type = _make_unreadable(how, path, monkeypatch)
    try:
        with pytest.raises(exc_type):
            store.append_dm("sol", "ariadne", "second", seq=2, ts="2026-12-14T00:01:00Z")
    finally:
        os.chmod(path, 0o600)
        monkeypatch.undo()  # the checks below read the file for real
    assert path.read_bytes() == before
    assert [m.body for m in store.read_dm_thread("ariadne", "sol")] == ["first"]


@pytest.mark.parametrize("how", ["eacces", "eio"])
def test_f1_wake_feed_skips_an_unreadable_thread_and_serves_the_rest(tmp_path, monkeypatch, how):
    from forum.coordination import SeqAllocator
    from forum.coordination.updates import build_updates

    store = FileStore(tmp_path)
    store.append_dm("sol", "ariadne", "healthy", seq=5, ts="2026-12-14T00:00:00Z")
    store.append_dm("borges", "ariadne", "unreadable", seq=6, ts="2026-12-14T00:00:00Z")
    bad = next(p for p in store.dm_dir.glob("*.md") if "borges" in p.name)
    _make_unreadable(how, bad, monkeypatch)

    out = build_updates(
        store, SeqAllocator(recover=lambda: 100), "ariadne",
        since=0, kinds=("dm",), now_fn=lambda: "2026-12-14T01:00:00Z",
    )
    bodies = [u["body"] for u in out["updates"] if u["kind"] == "dm"]
    assert bodies == ["healthy"]


def test_f2_wake_feed_does_not_swallow_an_error_that_is_not_io(tmp_path, monkeypatch):
    # The feed skips the availability class only (refused path, bad bytes,
    # OSError). A programming error from the store must still fail the feed,
    # so widening the handler to a bare Exception goes red here.
    from forum.coordination import SeqAllocator
    from forum.coordination.updates import build_updates

    store = FileStore(tmp_path)
    store.append_dm("sol", "ariadne", "healthy", seq=5, ts="2026-12-14T00:00:00Z")

    def _bug(p, *args, **kwargs):
        raise RuntimeError("store bug, not an I/O error")

    monkeypatch.setattr(store_file, "_read_store_file_text", _bug)
    with pytest.raises(RuntimeError, match="store bug"):
        build_updates(
            store, SeqAllocator(recover=lambda: 100), "ariadne",
            since=0, kinds=("dm",), now_fn=lambda: "2026-12-14T01:00:00Z",
        )


def test_n1_thread_that_is_not_a_regular_file_is_refused_not_empty(tmp_path):
    # Third state at the DM sites: a directory where the thread file should be
    # is refused (InvalidDmPath), neither read as no thread nor overwritten.
    from forum.coordination.store_file import InvalidDmPath

    store = FileStore(tmp_path)
    store.append_dm("ariadne", "sol", "first", seq=1, ts="2026-12-14T00:00:00Z")
    path = _thread_file(store)
    path.unlink()
    path.mkdir()
    with pytest.raises(InvalidDmPath):
        store.read_dm_thread("ariadne", "sol")
    with pytest.raises(InvalidDmPath):
        store.append_dm("ariadne", "sol", "second", seq=2, ts="2026-12-14T00:00:00Z")
    assert path.is_dir()


def test_r3_missing_thread_is_still_no_thread(tmp_path):
    store = FileStore(tmp_path)
    assert store.read_dm_thread("ariadne", "sol") == []
    store.append_dm("ariadne", "sol", "first", seq=1, ts="2026-12-14T00:00:00Z")
    assert [m.body for m in store.read_dm_thread("ariadne", "sol")] == ["first"]


# Every ``except OSError`` in store_file.py, by enclosing function, with its
# verdict on each of the three states: absent, unreadable, and present but not
# a regular file (a FIFO, a device, a directory). "open" means the site still
# cannot tell that state from absent where it matters; the reason and the
# reachability are written beside it.
_STATES = ("absent", "unreadable", "not_regular")

_VERDICTS = {
    "_read_store_file_text": {
        "absent": "FileNotFoundError re-raised: the caller decides",
        "unreadable": "re-raised (EACCES, EIO and every other OSError but ELOOP)",
        "not_regular": (
            "returns None after the open, from fstat on the fd (a symlink: "
            "ELOOP under O_NOFOLLOW, also None)"
        ),
    },
    "_scan_text": {
        "absent": "ENOENT returns _VANISHED, skipped and not counted",
        "unreadable": (
            "returns _UNREADABLE (lstat says a regular file): scan_projects "
            "counts it as refused, recover_seq lists it and recovery is "
            "INCOMPLETE (closed, #4512)"
        ),
        "not_regular": (
            "the core's None passes through, or None after a failed open on a "
            "non-regular kind (via _classify_failed_read): counted by "
            "scan_projects, skipped by recover_seq"
        ),
    },
    "_classify_failed_read": {
        "absent": "FileNotFoundError at lstat: _VANISHED, skipped and not counted",
        "unreadable": (
            "a regular file, or one lstat cannot stat: _UNREADABLE (the "
            "conservative direction: hold, never skip)"
        ),
        "not_regular": "None: a symlink or a non-regular kind whose open failed",
    },
    "read_project": {
        "absent": "FileNotFoundError only: None, no such project",
        "unreadable": (
            "propagates (tagged for the server's fixed 503); never None, so "
            "init cannot read it as free to create (closed, #4512)"
        ),
        "not_regular": (
            "raises ProjectNotReadable (the core's None, or EACCES on a "
            "mode-0 FIFO or directory told apart by lstat); never None "
            "(closed, #4512)"
        ),
    },
}


def test_s1_every_verdict_covers_the_three_states():
    for site, verdict in _VERDICTS.items():
        assert set(verdict) == set(_STATES), (site, sorted(verdict))
        assert all(isinstance(v, str) and v.strip() for v in verdict.values()), site


def _oserror_handlers():
    src = Path(store_file.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = []

    def names(node):
        if node is None:
            return []
        if isinstance(node, ast.Tuple):
            return [n for e in node.elts for n in names(e)]
        if isinstance(node, ast.Name):
            ident = node.id
        elif isinstance(node, ast.Attribute):
            ident = node.attr
        else:
            return []
        # IOError and EnvironmentError are the same class as OSError.
        return ["OSError" if ident in ("IOError", "EnvironmentError") else ident]

    def walk(node, func):
        for child in ast.iter_child_nodes(node):
            f = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.ExceptHandler) and "OSError" in names(child.type):
                found.append((func, child.lineno))
            walk(child, f)

    walk(tree, "<module>")
    return found


def test_s1_every_broad_oserror_handler_has_a_verdict():
    handlers = _oserror_handlers()
    assert len(handlers) >= 2, f"sweep found too few handlers to be live: {handlers}"
    funcs = [f for f, _ in handlers]
    assert len(funcs) == len(set(funcs)), f"a function holds two OSError handlers: {handlers}"
    assert set(funcs) == set(_VERDICTS), (
        "except OSError sites changed; give each new one a verdict (absent / "
        f"unreadable / not a regular file): found {sorted(handlers)}, "
        f"verdicts for {sorted(_VERDICTS)}"
    )


def test_s1_dm_sites_catch_only_file_not_found():
    funcs = {f for f, _ in _oserror_handlers()}
    assert "read_dm_thread" not in funcs
    assert "append_dm" not in funcs
