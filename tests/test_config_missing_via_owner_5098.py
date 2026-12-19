"""#5098 (part of #2652), ledger row 84: `engram_core._refuse_config_missing` classifies the store through a typed owner
method, `store_class`, behind `engramd.config_missing_reads_via_owner` (default OFF), and keeps one `mode=ro` connect
for the owner-down case.

Contract source: the design seat's ruling on engram-agents/engram#2652 (comment 7636604706, item 3); the flag name is
the module's own naming rule (the read flags name their caller). Cells, each written before the change:

  The refusal (`_refuse_config_missing`, config.json absent, guards on):
    C1  flag ON, an owner answering: the classification comes from ONE `store_class` owner call and the store is
        never opened; all three kinds are reachable (seeded -> ConfigMissingError, 0 axioms -> seedless + pack
        sentence, no nodes table -> damaged); the on-disk store DISAGREES with the answer, so only the answer can
        produce the verdict
    C2  flag ON, owner down (ping: Unavailable reason `down`): the one `mode=ro` connect runs; the message names the
        path ("classified by a direct read-only open"); C1's message names "classified through the owner"
    C3  flag ON, owner up but failing (a refused or indeterminate ping, a refused / timed-out / predating /
        malformed `store_class`): ConfigMissingError with a sentence that says the classification declined, NEVER the
        direct open, NEVER the damaged verdict (the on-disk store is made damaged, so either mistake is visible)
    C4  flag OFF: the owner is never contacted, one `mode=ro` connect, and every wording is byte-identical to the
        current one (compared with the module's own builders, not retyped)
    C4b the key is not in DEFAULT_ON and a missing config reads it OFF
    C4c `_get_db` (guards on) reaches the same classification and writes nothing
  Store identity (#5164 item 1: the ping must name THIS process's store before `store_class` is trusted):
    I1  same store, same spelling: the verdict is used (damaged still produces damaged)
    I2  the same store through a symlink or a `..` path: still the verdict (realpath, not string equality)
    I3  a different store: declined, the reason names BOTH paths, and `store_class` was never called
    I4  a ping result that is not a dict or has no `store_path`: declined, never down, never damaged
    I5  `store_path` present but not a string: declined
    I6  a ping Unavailable(down): ("down", None), unchanged
    I7  a matching owner answering seeded: the normal seeded path, unchanged
  The owner (`store_class`, kind `read`):
    O1  answers exactly {"nodes_table": bool, "axiom_count": int} for the store's own contents
    O2  takes no parameters: any key is refused by name and nothing is read
    O3  not in NO_STORE_METHODS: a displaced store is refused and the read never runs
    O4  kind `read` in `_method_kinds`; owner stopping -> `owner_stopping`
    O5  a store with no `nodes` table answers nodes_table False and axiom_count 0 without raising
    O6  a malformed result from the read is an error answer, never coerced
    O7  the two facts are read on the read-only client connection (a write through it is refused)
    O8  a REAL owner answers `_refuse_config_missing` end to end
  Version, ledger:
    V1  CONTRACT_VERSION == "1.6" (an added method is a MINOR change) and a real owner reports it
    L1  row 84 is `behind-flag`, names the flag and the three paths; the direct ceiling is 3 (6 before S-2 and slice 4 of #5100); the checker passes
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _owner_platform import requires_linux_owner  # noqa: E402
from _owner_store import stamp_current_schema  # noqa: E402
from test_store_read_2652_unit02 import _unavailable, build_store  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import engram_core  # noqa: E402
import engram_walguard  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402
import engramd_owner_flags as flags  # noqa: E402

KEY = "config_missing_reads_via_owner"
LEDGER = REPO / "docs" / "internal" / "2652-migration-ledger.md"
CHECKER = REPO / "tools" / "check_2652_ledger.py"

OWNER_NOTE = "classified through the owner"
DIRECT_NOTE = "classified by a direct read-only open"
DECLINED = "classification declined"
DAMAGED_PHRASE = "not a readable ENGRAM database"
SEED_PHRASE = "has no seed nodes"


# ------------------------------------------------------------------------------------------ fixtures

@pytest.fixture
def home(monkeypatch):
    d = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp")).resolve()
    monkeypatch.setenv("ENGRAM_HOME", str(d))
    monkeypatch.setenv("HOME", str(d))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(engram_core, "DATA_DIR", d)
    monkeypatch.setattr(engram_core, "DB_PATH", d / "knowledge.db")
    monkeypatch.setattr(engram_core, "CONFIG_PATH", d / "config.json")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def flag_on(monkeypatch):
    """config.json is absent on this path, so a flag is ON only through DEFAULT_ON (the module's own rule)."""
    monkeypatch.setattr(flags, "DEFAULT_ON", frozenset(flags.DEFAULT_ON | {KEY}))


class Opens:
    """Every sqlite3.connect of the store made by THIS thread (the real owner's threads connect too)."""

    def __init__(self, monkeypatch, db):
        self.db = os.path.realpath(db)
        self.targets = []
        self.thread = threading.get_ident()
        real = sqlite3.connect

        def spy(database, *a, **kw):
            if threading.get_ident() == self.thread:
                t = str(database)
                bare = t[5:].split("?", 1)[0] if t.startswith("file:") else t
                from urllib.parse import unquote
                if os.path.realpath(unquote(bare)) == self.db:
                    self.targets.append(t)
            return real(database, *a, **kw)

        monkeypatch.setattr(sqlite3, "connect", spy)


class OwnerScript:
    """Replaces `engramd_client.read`: a scripted answer per method, every call recorded."""

    def __init__(self, monkeypatch, answers):
        self.answers = answers
        self.calls = []
        monkeypatch.setattr(ec, "read", self._read)

    def _read(self, method, params, **kw):
        self.calls.append((method, params))
        answer = self.answers[method]
        return answer(ec) if callable(answer) else answer

    def names(self):
        return [c[0] for c in self.calls]


def _ok(result):
    return lambda c: c.Ok(result=result)


def _ping_ok(store_path=None):
    """A ping Ok whose `store_path` is this process's DB_PATH unless the cell names another spelling of it (or
    another store). Read at answer time, not at collection time, so the `home` fixture's DB_PATH is in view."""
    def answer(c):
        path = str(engram_core.DB_PATH) if store_path is None else str(store_path)
        return c.Ok(result={"contract_version": "1.5", "store_path": path})
    return answer


def _rejected(reason, detail="d", remedy="r", commit=None):
    return lambda c: c.Rejected(reason=reason, detail=detail, remedy=remedy)


def classify(**facts):
    return _ok({"nodes_table": facts.get("nodes_table", True), "axiom_count": facts.get("axiom_count", 3)})


def refuse():
    """Run the refusal; return the exception it raises (it never returns)."""
    with pytest.raises(BaseException) as ei:
        engram_core._refuse_config_missing()
    return ei.value


def seeded(home):
    return build_store(home, axioms=3)


def seedless(home):
    return build_store(home, axioms=0)


def no_nodes_table(home):
    db = home / "knowledge.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE other (x)")
    con.commit()
    con.close()
    return db


# ------------------------------------------------------------------------------------------ C1

def test_c1_seeded_answer_is_config_missing_from_one_owner_call_and_the_store_is_never_opened(home, monkeypatch):
    seedless(home)  # the file would say "seedless": only the owner's answer can say "seeded"
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=True, axiom_count=3)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert script.names().count("store_class") == 1, script.calls
    assert script.calls[script.names().index("store_class")][1] == {}
    assert opens.targets == [], "flag ON and an owner answering: no direct open of the store"
    assert OWNER_NOTE in str(exc), str(exc)
    assert DIRECT_NOTE not in str(exc)


def test_c1_zero_axioms_answer_is_the_seedless_refusal_with_the_pack_sentence(home, monkeypatch):
    seeded(home)  # the file says "seeded"
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=True, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert type(exc) is RuntimeError, repr(exc)
    text = str(exc)
    assert SEED_PHRASE in text and engram_core._PACK_SENTENCE in text, text
    assert OWNER_NOTE in text
    assert script.names().count("store_class") == 1 and opens.targets == []


def test_c1_no_nodes_table_answer_is_the_damaged_refusal(home, monkeypatch):
    seeded(home)  # the file says "seeded"
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert type(exc) is RuntimeError, repr(exc)
    assert DAMAGED_PHRASE in str(exc) and "no nodes table" in str(exc), str(exc)
    assert OWNER_NOTE in str(exc)
    assert script.names().count("store_class") == 1 and opens.targets == []


# ------------------------------------------------------------------------------------------ C2

@pytest.mark.parametrize("build,kind", [
    pytest.param(seeded, "config_missing", id="seeded"),
    pytest.param(seedless, "seedless", id="seedless"),
    pytest.param(no_nodes_table, "damaged", id="damaged"),
])
def test_c2_owner_down_runs_the_one_direct_open_and_names_the_path(home, monkeypatch, build, kind):
    build(home)
    flag_on(monkeypatch)  # nothing is listening: the real client answers Unavailable(down)
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert len(opens.targets) == 1 and "mode=ro" in opens.targets[0], opens.targets
    assert DIRECT_NOTE in str(exc), str(exc)
    assert OWNER_NOTE not in str(exc)
    if kind == "config_missing":
        assert isinstance(exc, engram_core._config_io.ConfigMissingError)
    elif kind == "seedless":
        assert type(exc) is RuntimeError and SEED_PHRASE in str(exc)
    else:
        assert type(exc) is RuntimeError and DAMAGED_PHRASE in str(exc)


def test_c2_a_down_ping_from_a_scripted_client_takes_the_same_path(home, monkeypatch):
    seeded(home)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _unavailable("down")})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError) and DIRECT_NOTE in str(exc)
    assert script.names() == ["ping"] and len(opens.targets) == 1


# ------------------------------------------------------------------------------------------ C3

FAILING = [
    pytest.param({"ping": _rejected("contract_version")}, id="ping-rejected"),
    pytest.param({"ping": _unavailable("timeout")}, id="ping-timeout"),
    pytest.param({"ping": _unavailable("busy")}, id="ping-busy"),
    pytest.param({"ping": _unavailable("path_too_long")}, id="ping-path-too-long"),
    pytest.param({"ping": _ping_ok(), "store_class": _rejected("unknown_operation")}, id="predates-the-method"),
    pytest.param({"ping": _ping_ok(), "store_class": _rejected("deadline_exceeded")}, id="store-class-indeterminate"),
    pytest.param({"ping": _ping_ok(), "store_class": _rejected("substrate_displaced")}, id="store-class-refused"),
    pytest.param({"ping": _ping_ok(), "store_class": _unavailable("timeout")}, id="store-class-timeout"),
    pytest.param({"ping": _ping_ok(), "store_class": _unavailable("down")}, id="store-class-down-after-ping"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True, "axiom_count": 3, "x": 1})},
                 id="malformed-extra-key"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True})}, id="malformed-missing-key"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({})}, id="malformed-empty"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": 1, "axiom_count": 3})},
                 id="malformed-nodes-table-int"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": "yes", "axiom_count": 3})},
                 id="malformed-nodes-table-str"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True, "axiom_count": True})},
                 id="malformed-axiom-count-bool"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True, "axiom_count": "3"})},
                 id="malformed-axiom-count-str"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True, "axiom_count": None})},
                 id="malformed-axiom-count-none"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok({"nodes_table": True, "axiom_count": -1})},
                 id="malformed-axiom-count-negative"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok(None)}, id="malformed-none-result"),
    pytest.param({"ping": _ping_ok(), "store_class": _ok([True, 3])}, id="malformed-list-result"),
]


@pytest.mark.parametrize("answers", FAILING)
@pytest.mark.parametrize("disk", [no_nodes_table, seeded], ids=["disk-damaged", "disk-seeded"])
def test_c3_an_owner_that_is_up_but_failing_declines_and_never_opens_nor_says_damaged(
        home, monkeypatch, answers, disk):
    disk(home)  # damaged on disk: a direct open would say "damaged"; seeded: it would say config-missing, unlabelled
    flag_on(monkeypatch)
    OwnerScript(monkeypatch, answers)
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert DECLINED in str(exc), str(exc)
    assert DAMAGED_PHRASE not in str(exc) and SEED_PHRASE not in str(exc)
    assert DIRECT_NOTE not in str(exc)
    assert opens.targets == [], "never the direct open beside an owner that is up"


@pytest.mark.parametrize("reason", [r for r in ec.UNAVAILABLE_REASONS if r != "down"])
def test_c3_every_unavailable_ping_reason_but_down_declines_and_never_opens(home, monkeypatch, reason):
    """Only `down` means nothing is listening. `busy_or_stuck` in particular is an owner that is up and sick (on Darwin
    a refused connect with a live pidfile). The reasons are read from the client's own constant, never retyped."""
    no_nodes_table(home)  # a direct open would say "damaged"
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _unavailable(reason)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert DECLINED in str(exc), str(exc)
    assert DAMAGED_PHRASE not in str(exc) and DIRECT_NOTE not in str(exc)
    assert opens.targets == [] and script.names() == ["ping"]


def test_c3_the_decline_names_why_for_a_predating_owner(home, monkeypatch):
    seeded(home)
    flag_on(monkeypatch)
    OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": _rejected("unknown_operation")})
    text = str(refuse())
    assert "predates store_class" in text and "restart the owner" in text, text


def test_c3_a_client_that_raises_is_a_decline_not_a_crash_and_not_a_direct_open(home, monkeypatch):
    seeded(home)
    flag_on(monkeypatch)

    def boom(*a, **kw):
        raise OSError("socket exploded")

    monkeypatch.setattr(ec, "read", boom)
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError) and DECLINED in str(exc)
    assert opens.targets == []


# ------------------------------------------------------------------------------------------ store identity (#5164 item 1)

def test_i1_same_store_same_spelling_uses_the_store_class_verdict(home, monkeypatch):
    seeded(home)  # the file says seeded: only the owner's verdict can say damaged
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert type(exc) is RuntimeError, repr(exc)
    assert DAMAGED_PHRASE in str(exc) and "no nodes table" in str(exc), str(exc)
    assert script.names().count("store_class") == 1
    assert opens.targets == []


@pytest.mark.parametrize("spelling", ["symlink", "dotdot"])
def test_i2_the_same_store_through_another_spelling_still_uses_the_store_class_verdict(
        home, monkeypatch, spelling):
    """The cell that proves realpath rather than string equality: an honest owner may spell this store through a
    symlink or a `..` path, and refusing it would cost the seat its owner path. Seeded on disk, damaged from the
    owner, so using the verdict is visible as the outcome."""
    seeded(home)
    if spelling == "symlink":
        (home / "alias.db").symlink_to(home / "knowledge.db")
        owner_db = home / "alias.db"
    else:
        (home / "sub").mkdir()
        owner_db = home / "sub" / ".." / "knowledge.db"
    assert str(owner_db) != str(engram_core.DB_PATH)
    assert os.path.realpath(owner_db) == os.path.realpath(engram_core.DB_PATH)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(owner_db),
                                       "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert type(exc) is RuntimeError, repr(exc)
    assert DAMAGED_PHRASE in str(exc) and "no nodes table" in str(exc), str(exc)
    assert script.names().count("store_class") == 1
    assert opens.targets == []


def test_i3_a_different_store_declines_names_both_paths_and_never_calls_store_class(home, monkeypatch):
    seeded(home)
    owner_db = home / "elsewhere" / "knowledge.db"
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(owner_db),
                                       "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    text = str(exc)
    assert DECLINED in text, text
    assert str(owner_db) in text and str(engram_core.DB_PATH) in text, text
    assert DAMAGED_PHRASE not in text and SEED_PHRASE not in text, text
    # checked BEFORE trusting it: the verdict must never be fetched for a store the owner does not serve
    assert script.names().count("store_class") == 0, script.calls
    assert opens.targets == []


@pytest.mark.parametrize("ping_result", [
    pytest.param({"contract_version": "1.5"}, id="no-store-path"),
    pytest.param(None, id="result-none"),
    pytest.param(["/x"], id="result-list"),
    pytest.param("store_path", id="result-str"),
])
def test_i4_a_ping_that_does_not_name_a_store_path_declines_and_is_never_down_or_damaged(
        home, monkeypatch, ping_result):
    seeded(home)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ok(ping_result),
                                       "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert DECLINED in str(exc), str(exc)
    assert DAMAGED_PHRASE not in str(exc) and DIRECT_NOTE not in str(exc)
    assert script.names() == ["ping"]
    assert opens.targets == []


@pytest.mark.parametrize("value", [123, None, ["/x"], {"path": "/x"}, True])
def test_i5_a_non_string_store_path_declines(home, monkeypatch, value):
    seeded(home)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ok({"contract_version": "1.5", "store_path": value}),
                                       "store_class": classify(nodes_table=False, axiom_count=0)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert DECLINED in str(exc), str(exc)
    assert DAMAGED_PHRASE not in str(exc) and DIRECT_NOTE not in str(exc)
    assert script.names() == ["ping"]
    assert opens.targets == []


def test_i6_owner_down_is_still_the_down_route(home, monkeypatch):
    seeded(home)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _unavailable("down")})
    assert engram_core._ask_owner_for_store_class() == ("down", None)
    assert script.names() == ["ping"]


def test_i7_matching_owner_with_a_seeded_answer_keeps_the_seeded_path(home, monkeypatch):
    seedless(home)  # the file says seedless: only the owner's seeded answer can produce this path
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=True, axiom_count=3)})
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert isinstance(exc, engram_core._config_io.ConfigMissingError), repr(exc)
    assert OWNER_NOTE in str(exc) and DIRECT_NOTE not in str(exc)
    assert script.names().count("store_class") == 1
    assert opens.targets == []


# ------------------------------------------------------------------------------------------ C4

def _plain_config_missing():
    return str(engram_core._config_io.ConfigMissingError(engram_core.CONFIG_PATH))


def test_c4_flag_off_never_contacts_the_owner_and_keeps_the_seeded_wording_byte_identical(home, monkeypatch):
    seeded(home)
    script = OwnerScript(monkeypatch, {})  # any owner call would KeyError
    opens = Opens(monkeypatch, home / "knowledge.db")
    exc = refuse()
    assert script.calls == [], script.calls
    assert len(opens.targets) == 1 and "mode=ro" in opens.targets[0]
    assert isinstance(exc, engram_core._config_io.ConfigMissingError)
    assert str(exc) == _plain_config_missing()


def test_c4_flag_off_seedless_wording_is_byte_identical(home, monkeypatch):
    seedless(home)
    script = OwnerScript(monkeypatch, {})
    exc = refuse()
    assert script.calls == []
    assert type(exc) is RuntimeError
    assert str(exc) == engram_core._seed_missing_message() + "\n\n" + engram_core._PACK_SENTENCE


def test_c4_flag_off_no_nodes_table_wording_is_byte_identical(home, monkeypatch):
    no_nodes_table(home)
    script = OwnerScript(monkeypatch, {})
    exc = refuse()
    assert script.calls == []
    assert type(exc) is RuntimeError
    assert str(exc) == engram_core._db_damaged_message("no nodes table")


def test_c4_flag_off_not_a_database_wording_is_byte_identical(home, monkeypatch):
    (home / "knowledge.db").write_bytes(b"this is not a sqlite file " * 8)
    script = OwnerScript(monkeypatch, {})
    try:
        c = sqlite3.connect(f"{(home / 'knowledge.db').absolute().as_uri()}?mode=ro", uri=True)
        c.execute("SELECT name FROM sqlite_master").fetchall()
        pytest.skip("this SQLite does not call a text file a non-database")
    except sqlite3.Error as probe:
        reason = f"{type(probe).__name__}: {probe}"
    exc = refuse()
    assert script.calls == []
    assert type(exc) is RuntimeError
    assert str(exc) == engram_core._db_damaged_message(reason)


def _raising_connect(monkeypatch, error):
    def connect(*a, **kw):
        raise error

    monkeypatch.setattr(sqlite3, "connect", connect)


def test_c4_flag_off_busy_wording_is_byte_identical(home, monkeypatch):
    seeded(home)
    script = OwnerScript(monkeypatch, {})
    err = sqlite3.OperationalError("database is locked")
    _raising_connect(monkeypatch, err)
    exc = refuse()
    assert script.calls == []
    assert isinstance(exc, engram_core._config_io.ConfigMissingError)
    assert str(exc) == str(engram_core._config_missing_with(engram_core._BUSY_SENTENCE))


def test_c4_flag_off_access_wording_is_byte_identical(home, monkeypatch):
    seeded(home)
    script = OwnerScript(monkeypatch, {})
    err = sqlite3.OperationalError("unable to open database file")
    if hasattr(sqlite3, "SQLITE_CANTOPEN"):
        err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
    _raising_connect(monkeypatch, err)
    exc = refuse()
    assert script.calls == []
    named = f"({type(err).__name__}: {err})"
    if engram_core._is_access_failure(err):
        expected = engram_core._config_missing_with(f"SQLite said {named}. {engram_core._ACCESS_SENTENCE}")
    else:
        expected = engram_core._config_missing_with(f"SQLite said {named}. {engram_core._GENERIC_SENTENCE}")
    assert str(exc) == str(expected)


def test_c4_flag_off_generic_wording_is_byte_identical(home, monkeypatch):
    seeded(home)
    script = OwnerScript(monkeypatch, {})
    err = sqlite3.DatabaseError("something odd")
    _raising_connect(monkeypatch, err)
    exc = refuse()
    assert script.calls == []
    named = f"({type(err).__name__}: {err})"
    assert str(exc) == str(engram_core._config_missing_with(f"SQLite said {named}. {engram_core._GENERIC_SENTENCE}"))


def test_c4b_the_key_is_not_default_on_and_a_missing_config_reads_it_off(home):
    assert KEY not in flags.DEFAULT_ON
    assert flags.flag_on(KEY, home / "config.json") is False
    assert KEY not in flags.owner_flags_on(home / "config.json")


# ------------------------------------------------------------------------------------------ C4c

def test_c4c_get_db_with_the_guards_on_reaches_the_owner_classification_and_writes_nothing(home, monkeypatch):
    seeded(home)
    monkeypatch.delenv("ENGRAM_NO_DB_GUARDS", raising=False)
    monkeypatch.delenv("ENGRAM_BOOTSTRAP", raising=False)
    flag_on(monkeypatch)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "store_class": classify(nodes_table=True, axiom_count=3)})
    before = sorted(p.name for p in home.iterdir())
    with pytest.raises(engram_core._config_io.ConfigMissingError) as ei:
        engram_core._get_db()
    assert OWNER_NOTE in str(ei.value)
    assert script.names().count("store_class") == 1
    assert sorted(p.name for p in home.iterdir()) == before, "nothing was written"
    assert not (home / "config.json").exists()


# ------------------------------------------------------------------------------------------ owner side

def _stamped_store(home: Path, axioms: int = 3) -> Path:
    db = build_store(home, axioms=axioms)
    stamp_current_schema(db)
    return db


@pytest.fixture
def owner(home):
    _stamped_store(home)
    o = eo.EngramdOwner(home, request_deadline=2.0)
    o.start(install_signal_handlers=False)
    try:
        yield o
    finally:
        o.stop()


def _sc(owner, params=None, timeout=5.0):
    return ec.read("store_class", {} if params is None else params, timeout=timeout, socket_path=owner.socket_path)


class _SpyGate:
    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError("the client-read gate was touched: %s" % name)


@requires_linux_owner
def test_o1_store_class_answers_exactly_the_two_facts_for_the_stores_own_contents(owner):
    result = _sc(owner)
    assert isinstance(result, ec.Ok), result
    assert result.result == {"nodes_table": True, "axiom_count": 3}
    assert list(result.result) == ["nodes_table", "axiom_count"] or sorted(result.result) == ["axiom_count", "nodes_table"]
    assert type(result.result["nodes_table"]) is bool and type(result.result["axiom_count"]) is int


@requires_linux_owner
def test_o1_a_store_with_zero_axioms_answers_zero(home):
    _stamped_store(home, axioms=0)
    o = eo.EngramdOwner(home, request_deadline=2.0)
    o.start(install_signal_handlers=False)
    try:
        result = _sc(o)
    finally:
        o.stop()
    assert isinstance(result, ec.Ok), result
    assert result.result == {"nodes_table": True, "axiom_count": 0}


@requires_linux_owner
@pytest.mark.parametrize("params", [{"x": 1}, {"nodes_table": True}, {"x": 1, "y": 2}])
def test_o2_any_parameter_is_refused_by_name_and_nothing_is_read(owner, params):
    real = owner._client_read_gate
    spy = _SpyGate()
    owner._client_read_gate = spy
    try:
        result = _sc(owner, params)
    finally:
        owner._client_read_gate = real
    assert isinstance(result, ec.Rejected), result
    assert result.reason == "invalid_params", result
    for key in params:
        assert key in result.detail, (key, result.detail)
    assert spy.touched == [], spy.touched


@requires_linux_owner
def test_o3_a_displaced_store_is_refused_and_the_read_never_runs(owner, monkeypatch):
    def displaced(path):
        raise engram_walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

    monkeypatch.setattr(engram_walguard, "assert_not_displaced", displaced)
    real = owner._client_read_gate
    spy = _SpyGate()
    owner._client_read_gate = spy
    try:
        result = _sc(owner)
    finally:
        owner._client_read_gate = real
    assert isinstance(result, ec.Rejected), result
    assert result.reason == "substrate_displaced", result
    assert spy.touched == [], spy.touched


@requires_linux_owner
def test_o4_kind_read_not_in_no_store_methods_and_stopping_is_answered_after_validation(owner):
    assert "store_class" in owner._methods
    assert owner._method_kinds.get("store_class") == "read"
    assert "store_class" not in eo.NO_STORE_METHODS
    assert eo.NO_STORE_METHODS == frozenset({"ping"})
    real = owner._client_read_gate
    owner._client_read_gate = None
    try:
        stopping = _sc(owner)
        invalid = _sc(owner, {"x": 1})
    finally:
        owner._client_read_gate = real
    assert isinstance(stopping, ec.Rejected) and stopping.reason == "owner_stopping", stopping
    assert isinstance(invalid, ec.Rejected) and invalid.reason == "invalid_params", invalid


def _gate_over(conn):
    return eo._ClientReadGate(conn, home=Path("/nonexistent"))


def test_o5_a_store_with_no_nodes_table_answers_false_and_zero_without_raising():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE other (x)")
    answer = _gate_over(conn).run_store_class(deadline=time.monotonic() + 5.0)
    assert answer == {"nodes_table": False, "axiom_count": 0}


def test_o5_a_store_with_a_nodes_table_counts_only_axioms():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE nodes (id TEXT, type TEXT)")
    conn.executemany("INSERT INTO nodes VALUES (?, ?)", [("a", "axiom"), ("b", "axiom"), ("c", "observation_factual")])
    answer = _gate_over(conn).run_store_class(deadline=time.monotonic() + 5.0)
    assert answer == {"nodes_table": True, "axiom_count": 2}


@requires_linux_owner
@pytest.mark.parametrize("bad", [
    pytest.param({"nodes_table": True, "axiom_count": True}, id="bool-count"),
    pytest.param({"nodes_table": 1, "axiom_count": 3}, id="int-flag"),
    pytest.param({"nodes_table": True, "axiom_count": "3"}, id="str-count"),
    pytest.param({"nodes_table": True}, id="missing-key"),
    pytest.param(None, id="none"),
    pytest.param(3, id="bare-int"),
])
def test_o6_a_malformed_read_result_is_an_error_never_coerced(owner, bad):
    def fake_run_client_read(deadline, run, family=None):
        return None, bad

    handler = getattr(owner, "_handle_store_class", None)
    assert handler is not None, "the owner has no _handle_store_class"
    owner._run_client_read = fake_run_client_read
    try:
        wire = handler({}, time.monotonic() + 5.0)
    finally:
        del owner._run_client_read
    assert wire["status"] == "rejected", wire
    assert "result" not in wire, wire


@requires_linux_owner
def test_o7_the_reads_run_on_the_read_only_client_connection(owner):
    gate = owner._client_read_gate
    with pytest.raises(sqlite3.Error):
        gate._conn.execute("INSERT INTO nodes (id, type, claim) VALUES ('zz', 'axiom', 'x')")


@requires_linux_owner
def test_o8_a_real_owner_answers_the_refusal_end_to_end(home, monkeypatch):
    _stamped_store(home, axioms=0)
    o = eo.EngramdOwner(home, request_deadline=2.0)
    o.start(install_signal_handlers=False)
    try:
        flag_on(monkeypatch)
        opens = Opens(monkeypatch, home / "knowledge.db")
        exc = refuse()
    finally:
        o.stop()
    assert type(exc) is RuntimeError and SEED_PHRASE in str(exc), repr(exc)
    assert OWNER_NOTE in str(exc)
    assert opens.targets == [], "the store was classified by the owner, not opened here"


# ------------------------------------------------------------------------------------------ V1, L1

def test_v1_the_added_method_bumps_the_minor_contract_version():
    assert ec.CONTRACT_VERSION == "1.6"


def _checker():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_2652_ledger_5098", CHECKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Removed-test: tests/test_config_missing_via_owner_5098.py::test_l1_row_84_is_behind_flag_names_the_flag_and_the_three_paths_and_the_ceiling_is_four — renamed to ..._is_three; slice 4 of #5100 moves row 76 out of the direct class, so the direct ceiling goes from 4 to 3
def test_l1_row_84_is_behind_flag_names_the_flag_and_the_three_paths_and_the_ceiling_is_three():
    mod = _checker()
    text = LEDGER.read_text(encoding="utf-8")
    states, problems = mod.row_states(text)
    assert not problems, problems
    assert dict(states)["84"] == "behind-flag"
    ceiling, problem = mod.section1_ceiling(text)
    assert problem is None, problem
    assert ceiling == 3
    assert len([n for n, v in states if v == "direct"]) == 3
    row = next(line for line in text.splitlines() if line.startswith("| 84 |"))
    assert f"engramd.{KEY}" in row
    low = row.lower()
    for phrase in ("owner answered", "owner down", "owner failing", "store_class"):
        assert phrase in low, phrase


def test_l1_the_ledger_checker_passes_on_the_real_tree():
    import subprocess

    r = subprocess.run([sys.executable, str(CHECKER), "--root", str(REPO)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
