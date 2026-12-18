"""Contract cells for engram#5275: the `engramd_client` reply types
(`Ok`, `Unavailable`, `Rejected`) stop being dataclasses so a fresh hook process
that imports `engramd_client` no longer loads `dataclasses` (and `inspect`, `ast`,
`dis` behind it) or `logging`.

Written BEFORE the swap. Cells 1-7 pin what the current frozen dataclasses do and
are green on base; cells 8 (`_FIELDS`) and 9 (the import-weight goal) are red on
base by design.
"""

from __future__ import annotations

import copy
import os
import pickle
import subprocess
import sys

import pytest

import engramd_client as ec  # noqa: F401
from engramd_client import Ok, Rejected, Unavailable

SRC_ENGRAM = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "engram"
)

OK_FULL = (1, "rid")
UNAVAIL_FULL = ("/s", 2.5, ["a"], ["h"], "det", "rid", "why", 77)
REJ_FULL = ("rsn", "det", "rem", "rid", "indeterminate")

# (class, field names in order, full positional args, minimal args, defaults)
CASES = [
    (Ok, ("result", "request_id"), OK_FULL, (1,), {"request_id": None}),
    (
        Unavailable,
        (
            "socket_path", "bound", "agent_steps", "human_steps",
            "detail", "request_id", "reason", "owner_pid",
        ),
        UNAVAIL_FULL,
        ("/s", 2.5, ["a"], ["h"]),
        {"detail": "", "request_id": None, "reason": None, "owner_pid": None},
    ),
    (
        Rejected,
        ("reason", "detail", "remedy", "request_id", "commit"),
        REJ_FULL,
        ("rsn", "det", "rem"),
        {"request_id": None, "commit": None},
    ),
]
IDS = [c[0].__name__ for c in CASES]
ARGS = "cls,names,full,minimal,defaults"

# A hashable variant of each class's full args (lists -> tuples), and a
# replacement value per field that differs from the value in the full args.
HASHABLE_FULL = {
    Ok: OK_FULL,
    Unavailable: ("/s", 2.5, ("a",), ("h",), "det", "rid", "why", 77),
    Rejected: REJ_FULL,
}
ALT = {
    "result": 2, "request_id": "rid2", "socket_path": "/t", "bound": 3.5,
    "agent_steps": ["b"], "human_steps": ["i"], "detail": "det2",
    "reason": "why2", "owner_pid": 78, "remedy": "rem2", "commit": "other",
}


def _vary(full, names, i, *, hashable=False):
    out = list(full)
    alt = ALT[names[i]]
    if hashable and isinstance(alt, list):
        alt = tuple(alt)
    assert alt != out[i]
    out[i] = alt
    return out


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_1_positional_order_and_defaults(cls, names, full, minimal, defaults):
    obj = cls(*full)
    assert [getattr(obj, n) for n in names] == list(full)
    short = cls(*minimal)
    for name, value in zip(names, minimal):
        assert getattr(short, name) == value
    for name, value in defaults.items():
        assert getattr(short, name) == value
    assert cls(**dict(zip(names, full))) == obj
    with pytest.raises(TypeError):
        cls(*full, "extra")
    with pytest.raises(TypeError):
        cls()


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_2_equality(cls, names, full, minimal, defaults):
    a, b = cls(*full), cls(*full)
    assert a == b
    assert not (a != b)
    other = list(full)
    other[-1] = "different" if not isinstance(other[-1], int) else other[-1] + 1
    assert cls(*other) != a
    for cls2, _n2, full2, *_ in CASES:
        if cls2 is not cls:
            assert not (a == cls2(*full2))
    assert a != full
    assert a != dict(zip(names, full))
    assert a is not None and not (a == None)  # noqa: E711


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_2c_each_field_alone_breaks_equality(cls, names, full, minimal, defaults):
    base = cls(*full)
    for i, n in enumerate(names):
        changed = cls(*_vary(full, names, i))
        assert changed != base, n
        assert not (changed == base), n
        assert base != changed, n


def test_2b_different_class_same_values():
    # Same field VALUES, different class: shared leading values.
    assert Ok("x", "r") != Rejected("x", "b", "c", "r")
    assert Rejected("a", "b", "c") != Unavailable("/s", 1.0, [], [])
    # The three real classes have different field counts, so their value tuples
    # can never coincide; a subclass is the only way to get a different class
    # with identical field values. (A dataclass compares `other.__class__ is
    # self.__class__`, so the subclass instance is not equal either way round.)
    class Twin(Ok):
        __slots__ = ()

    assert Twin(1, "r") != Ok(1, "r")
    assert Ok(1, "r") != Twin(1, "r")


def test_3_hashing():
    assert hash(Ok(1, "r")) == hash(Ok(1, "r"))
    assert {Ok(1, "r"): 1}[Ok(1, "r")] == 1
    assert hash(Rejected("a", "b", "c")) == hash(Rejected("a", "b", "c"))
    with pytest.raises(TypeError):
        hash(Ok([1], "r"))  # unhashable result
    with pytest.raises(TypeError):
        hash(Unavailable(*UNAVAIL_FULL))  # holds lists
    with pytest.raises(TypeError):
        hash(Unavailable("/s", 1.0, [], []))


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_3b_unequal_instances_hash_differently(cls, names, full, minimal, defaults):
    hfull = HASHABLE_FULL[cls]
    base = cls(*hfull)
    assert hash(base) == hash(cls(*hfull))
    for i, n in enumerate(names):
        changed = cls(*_vary(hfull, names, i, hashable=True))
        assert changed != base, n
        assert hash(changed) != hash(base), n


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_4_repr_shows_every_field(cls, names, full, minimal, defaults):
    vals = {
        "result": "RESULT_SENTINEL", "request_id": "RID_SENTINEL",
        "socket_path": "/SOCK_SENTINEL", "bound": 123.5,
        "agent_steps": ["AGENT_SENTINEL"], "human_steps": ["HUMAN_SENTINEL"],
        "detail": "DETAIL_SENTINEL", "reason": "REASON_SENTINEL",
        "owner_pid": 424242, "remedy": "REMEDY_SENTINEL",
        "commit": "COMMIT_SENTINEL",
    }
    obj = cls(*[vals[n] for n in names])
    text = repr(obj)
    assert text.startswith(cls.__name__ + "(")
    for n in names:
        v = vals[n]
        needle = v[0] if isinstance(v, list) else v
        assert str(needle) in text, (n, text)


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_5_immutable(cls, names, full, minimal, defaults):
    obj = cls(*full)
    for n in names:
        with pytest.raises(AttributeError):
            setattr(obj, n, "x")
        with pytest.raises(AttributeError):
            delattr(obj, n)
    with pytest.raises(AttributeError):
        obj.brand_new_attribute = 1
    assert [getattr(obj, n) for n in names] == list(full)


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_6_truthy(cls, names, full, minimal, defaults):
    assert bool(cls(*full)) is True
    assert bool(cls(*minimal)) is True
    assert "__bool__" not in vars(cls)
    assert "__len__" not in vars(cls)


def test_7_value_property():
    assert Ok("answer").value == "answer"
    with pytest.raises(AttributeError):
        Unavailable(*UNAVAIL_FULL).value
    with pytest.raises(AttributeError):
        Rejected(*REJ_FULL).value


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
def test_8_fields_attribute(cls, names, full, minimal, defaults):
    assert cls._FIELDS == names
    assert isinstance(cls._FIELDS, tuple)


def test_9_import_is_light():
    code = (
        "import sys; sys.path.insert(0, %r); import engramd_client; "
        "bad = [m for m in ('dataclasses', 'logging', 'inspect') if m in sys.modules]; "
        "print(','.join(bad)); sys.exit(1 if bad else 0)" % SRC_ENGRAM
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, (
        f"engramd_client import loaded: {proc.stdout.strip()!r} {proc.stderr[-500:]}"
    )


@pytest.mark.parametrize(ARGS, CASES, ids=IDS)
@pytest.mark.parametrize(
    "roundtrip",
    [
        lambda x: pickle.loads(pickle.dumps(x)),
        copy.copy,
        copy.deepcopy,
    ],
    ids=["pickle", "copy", "deepcopy"],
)
def test_10_round_trips_stay_equal_and_frozen(
    roundtrip, cls, names, full, minimal, defaults
):
    obj = cls(*full)
    clone = roundtrip(obj)
    assert type(clone) is cls
    assert clone == obj
    assert [getattr(clone, n) for n in names] == list(full)
    for n in names:
        with pytest.raises(AttributeError):
            setattr(clone, n, "x")
    with pytest.raises(AttributeError):
        clone.brand_new_attribute = 1


def test_11_pidfile_warn_logs_on_the_logger_named_engram_pidfile(caplog):
    # `_warn` imports logging lazily (#5275) but its logger name must stay `engram_pidfile`, so a capture on
    # logger="engram_pidfile" still sees the records (the contract its own comment states).
    import logging

    import engram_pidfile

    with caplog.at_level(logging.WARNING, logger="engram_pidfile"):
        engram_pidfile._warn("pidfile cell %s", "x")
    records = [r for r in caplog.records if r.name == "engram_pidfile" and r.levelno == logging.WARNING]
    assert [r.getMessage() for r in records] == ["pidfile cell x"], caplog.records
