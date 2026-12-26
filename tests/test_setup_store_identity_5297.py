"""Contract cells for #5297 (S-3a phase 2, cell 5c): setup routing checks WHICH store the owner serves.

`_classify_owner_for_setup` used to call any `Ok` ping "live", so an owner on this home's socket that serves ANOTHER
store (or names none) was sent `ensure_setup`, which ran on the wrong store while this process's own store was never
set up or checked. Contract: an `Ok` ping is "live" only when `_owner_store_identity` says "same"; every other verdict is
the class "other_store", routed like "failing" (no `ensure_setup`, never `direct`, read-only schema probe, cached for
the failing window) with its own wording, and the refusal carries no raw path.

The fake owner machinery is the one the S-2 setup-routing cells use (`test_owner_setup_via_owner_s2_pr2`)."""
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_core  # noqa: E402
from tools import _owner_read  # noqa: E402

from test_owner_setup_via_owner_s2_pr2 import (  # noqa: E402,F401  (home is a fixture, used by name)
    _answer,
    _core,
    _fake_client,
    _real_store_at,
    _write_config,
    home,
)

WORDING = "serves a different store, or names none"
REMEDY = "Stop that owner and start the owner of this home's store."
_OWNER_MARKER = "/nonexistent-owner-store-5297/knowledge.db"


def _setup(home, monkeypatch, result_fn, *, behind=False):
    """A real store (current, or one rung behind), a fake owner whose Ok ping carries `result_fn(core)`, and a spy
    on every write sent to the owner. Returns (core, asked, pings)."""
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1 if behind else latest)
    _write_config(home, flag=True)
    core = _core()
    pings = []

    def ping(ns):
        ok = ns.Ok()
        ok.result = result_fn(core)
        return ok
    client = _fake_client(ping)
    inner = client.read

    def read(method, params, **kw):
        pings.append(method)
        return inner(method, params, **kw)
    client.read = read
    monkeypatch.setattr(_owner_read, "import_runtime", lambda module: client)
    asked = []

    def write(spec, method, params, request_id=None):
        asked.append(method)
        return _answer()
    monkeypatch.setattr(_owner_read, "write", write)
    return core, asked, pings


def _other_store(core):
    return {"store_path": str(Path(tempfile.gettempdir()) / "some-other-home-5297" / "knowledge.db")}


def _unnamed(core):
    return {}


def _marker(core):
    return {"store_path": _OWNER_MARKER}


def _patch_realpath_raising(monkeypatch):
    real = os.path.realpath

    def realpath(p, *a, **k):
        if str(p) == _OWNER_MARKER:
            raise OSError("injected realpath failure")
        return real(p, *a, **k)
    monkeypatch.setattr(os.path, "realpath", realpath)


REFUSING = [("5c-1 another store", _other_store, False),
            ("5c-2 no store_path", _unnamed, False),
            ("5c-3 realpath raises", _marker, True)]


@pytest.mark.parametrize("name,result_fn,patch_realpath", REFUSING, ids=[c[0] for c in REFUSING])
def test_5c_1_to_3_an_owner_that_does_not_name_this_store_is_never_sent_ensure_setup(
        home, monkeypatch, name, result_fn, patch_realpath):
    # a store one rung behind: the refusal must be raised, with the new wording
    core, asked, _ = _setup(home, monkeypatch, result_fn, behind=True)
    if patch_realpath:
        _patch_realpath_raising(monkeypatch)
    with pytest.raises(core.OwnerSetupRefused) as ei:
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    assert WORDING in str(ei.value) and REMEDY in str(ei.value), str(ei.value)
    assert asked == [], f"ensure_setup was sent {len(asked)} time(s) to an owner of another store"


@pytest.mark.parametrize("name,result_fn,patch_realpath", REFUSING, ids=[c[0] for c in REFUSING])
def test_5c_1_to_3_on_a_current_store_the_route_is_current_and_nothing_is_sent(
        home, monkeypatch, name, result_fn, patch_realpath):
    core, asked, _ = _setup(home, monkeypatch, result_fn)
    if patch_realpath:
        _patch_realpath_raising(monkeypatch)
    assert core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER) == ("current", None)
    assert asked == []


def _spell_symlink(core, home):
    link = home / "link-to-store.db"
    link.symlink_to(core.DB_PATH)
    return str(link)


def _spell_dotdot(core, home):
    (home / "sub").mkdir(exist_ok=True)
    return str(home / "sub" / ".." / Path(core.DB_PATH).name)


@pytest.mark.parametrize("spell", [_spell_symlink, _spell_dotdot], ids=["symlink", "dotdot"])
def test_5c_4_the_same_store_spelled_through_a_symlink_or_dotdot_is_routed_as_today(home, monkeypatch, spell):
    core, asked, _ = _setup(home, monkeypatch, lambda c: {"store_path": spell(c, home)})
    route, answer = core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    assert (route, answer is not None) == ("answered", True)
    assert asked == ["ensure_setup"]


@pytest.mark.parametrize("name,result_fn,patch_realpath", REFUSING, ids=[c[0] for c in REFUSING])
def test_5c_5_the_refusal_names_the_problem_in_words_and_holds_no_raw_path(
        home, monkeypatch, name, result_fn, patch_realpath):
    core, _, _ = _setup(home, monkeypatch, result_fn, behind=True)
    if patch_realpath:
        _patch_realpath_raising(monkeypatch)
    with pytest.raises(core.OwnerSetupRefused) as ei:
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    text = str(ei.value)
    assert WORDING in text
    stray = re.findall(r"(?<![\w<>])/[\w.\-]+(?:/[\w.\-]*)*", text)
    assert stray == [], f"path-shaped token(s) in the refusal: {stray}"
    # `capped_for_agent` rewrites any path that reaches the text into `<home>` / `<path>`, so a pasted verdict detail
    # would pass the check above; the fixed wording holds no path at all, so neither marker may appear.
    assert "<path>" not in text and "<home>" not in text, f"a path reached the refusal text: {text}"
    for raw in (_OWNER_MARKER, "some-other-home-5297", str(core.DB_PATH), str(home)):
        assert raw not in text


def test_5c_6_the_other_store_kind_is_cached_beside_the_time(home, monkeypatch):
    core, asked, pings = _setup(home, monkeypatch, _other_store, behind=True)
    messages = []
    for _ in range(2):
        with pytest.raises(core.OwnerSetupRefused) as ei:
            core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
        messages.append(str(ei.value))
    assert WORDING in messages[0]
    assert WORDING in messages[1], f"the second call, inside the window, lost the kind: {messages[1]}"
    assert pings.count("ping") == 1, "the second call inside the window pinged again"
    assert asked == []


@pytest.mark.parametrize("behind", [False, True], ids=["current-store", "behind-store"])
def test_5c_7_a_hook_class_caller_beside_an_owner_of_another_store_sends_nothing_and_returns(
        home, monkeypatch, behind):
    core, asked, _ = _setup(home, monkeypatch, _other_store, behind=behind)
    if behind:
        with pytest.raises(core.OwnerSetupRefused) as ei:
            core._decide_setup_beside_owner(core.SETUP_WAIT_HOOK)
        assert WORDING in str(ei.value)
    else:
        assert core._decide_setup_beside_owner(core.SETUP_WAIT_HOOK) == ("current", None)
    assert asked == []
