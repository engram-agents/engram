"""The telemetry gate names an excluded dynamic call by what it is (issue 4810).

An exclusion excuses exactly the calls it describes, in the function it names.
A call it does not describe is never excused, wherever it stands. An exclusion
that describes nothing is an error, never a leftover.

The key of an exclusion is (file, function, call), plus an optional `count`.
Cells 1 to 12 below follow the brief of the change.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
from tools import telemetry_manifest_gate as gate  # noqa: E402

GATE_PATH = os.path.join(REPO_ROOT, "src", "engram", "tools", "telemetry_manifest_gate.py")
PLACEHOLDER = "<why this call is harmless>"

# One dispatch-table call in one function: the smallest excluded shape.
BASE_SRC = (
    "TABLE = {}\n"
    "\n"
    "\n"
    "def f(k):\n"
    "    return TABLE[k](1)\n"
)
BASE_CALL = "TABLE[k](1)"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _tree(root, files: dict) -> str:
    for rel, text in files.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)
    return str(root)


def _entry(file="m.py", function="f", call=BASE_CALL, **extra) -> dict:
    out = {"file": file, "function": function, "call": call, "reason": "pure dispatch table"}
    out.update(extra)
    return out


def _manifest(entries) -> dict:
    return {
        "source_root": ".",
        "mechanisms": [],
        "telemetry": {"dynamic_dispatch_exclusions": list(entries)},
    }


def _run(root, entries):
    return gate.run_gate(str(root), _manifest(entries))


def _real_manifest() -> dict:
    return gate.load_manifest()


def _real_src_root() -> str:
    return gate.source_root(_real_manifest(), gate.REPO_ROOT)


def _cli(*args):
    return subprocess.run([sys.executable, GATE_PATH, *args], capture_output=True, text=True)


def _pasted_entries(text: str) -> list:
    found = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            found.append(json.loads(s))
    return found


# ---------------------------------------------------------------------------
# cell 1: blank lines above an excluded call change nothing
# ---------------------------------------------------------------------------


def test_cell1_blank_lines_above_every_excluded_call_stay_clean(tmp_path):
    manifest = _real_manifest()
    src_root = _real_src_root()
    entries = manifest["telemetry"]["dynamic_dispatch_exclusions"]
    files = sorted({e["file"] for e in entries})
    plain, shifted = tmp_path / "plain", tmp_path / "shifted"
    for dest, pad in ((plain, ""), (shifted, "\n" * 10)):
        for rel in files:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(os.path.join(src_root, rel), encoding="utf-8") as fh:
                target.write_text(pad + fh.read(), encoding="utf-8")

    rep_plain = gate.run_gate(str(plain), manifest)
    rep_shifted = gate.run_gate(str(shifted), manifest)

    # the shift is real: every hit moved by exactly ten lines
    assert rep_plain.dynamic_hits
    assert sorted(h.lineno + 10 for h in rep_plain.dynamic_hits) == sorted(h.lineno for h in rep_shifted.dynamic_hits)
    for rep in (rep_plain, rep_shifted):
        assert rep.unresolved_dynamic_hits == []
        assert rep.stale_exclusions == []
        assert rep.malformed_exclusions == []


# ---------------------------------------------------------------------------
# cell 2: an excluded call moves, a NEW dynamic call stands on its old line
# ---------------------------------------------------------------------------

MOVED_SRC = (
    "TABLE = {}\n"
    "OTHER = {}\n"
    "\n"
    "def h(k):\n"
    "    return OTHER[k](2)\n"  # line 5: the old line of the excluded call
    "\n"
    "def f(k):\n"
    "    return TABLE[k](1)\n"
)


def test_cell2_new_call_on_the_old_line_is_unresolved(tmp_path):
    root = _tree(tmp_path, {"m.py": MOVED_SRC})
    report = _run(root, [_entry()])

    new_call = [h for h in report.dynamic_hits if h.function == "h"]
    assert len(new_call) == 1 and new_call[0].lineno == 5, "fixture: the new call must stand on old line 5"
    assert report.unresolved_dynamic_hits == new_call
    assert report.stale_exclusions == []
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cells 3 and 4: renamed function, edited call
# ---------------------------------------------------------------------------


def test_cell3_renamed_function_is_unresolved_and_stale(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC.replace("def f(", "def f2(")})
    report = _run(root, [_entry()])

    assert [(h.function, h.call) for h in report.unresolved_dynamic_hits] == [("f2", BASE_CALL)]
    assert [(s.file, s.function, s.call) for s in report.stale_exclusions] == [("m.py", "f", BASE_CALL)]
    assert not gate.check_ok(report)


def test_cell3_stale_entry_is_named_by_the_command_line(tmp_path):
    root = _tree(tmp_path / "src", {"m.py": BASE_SRC.replace("def f(", "def f2(")})
    mpath = tmp_path / "tiers.json"
    mpath.write_text(json.dumps(_manifest([_entry()])), encoding="utf-8")
    res = _cli("--check", "--manifest", str(mpath), "--src-root", root)
    assert res.returncode == 1
    assert "stale" in res.stderr.lower()
    assert "m.py" in res.stderr and BASE_CALL in res.stderr


def test_cell4_edited_call_is_unresolved_and_stale(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC.replace("TABLE[k](1)", "TABLE[k](2)")})
    report = _run(root, [_entry()])

    assert [h.call for h in report.unresolved_dynamic_hits] == ["TABLE[k](2)"]
    assert [s.call for s in report.stale_exclusions] == [BASE_CALL]
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell 5: the same call twice in one function, and count
# ---------------------------------------------------------------------------

TWICE_SRC = (
    "TABLE = {}\n"
    "\n"
    "\n"
    "def f(k):\n"
    "    a = TABLE[k](1)\n"
    "    b = TABLE[k](1)\n"
    "    return a, b\n"
)


def test_cell5_count_one_fails_with_both_listed(tmp_path):
    root = _tree(tmp_path, {"m.py": TWICE_SRC})
    report = _run(root, [_entry()])

    assert sorted(h.lineno for h in report.unresolved_dynamic_hits) == [5, 6]
    assert report.stale_exclusions == []
    assert not gate.check_ok(report)


@pytest.mark.parametrize("count", [None, 1])
def test_cell5_default_and_explicit_one_are_the_same(tmp_path, count):
    root = _tree(tmp_path, {"m.py": TWICE_SRC})
    extra = {} if count is None else {"count": count}
    assert len(_run(root, [_entry(**extra)]).unresolved_dynamic_hits) == 2


def test_cell5_count_two_passes(tmp_path):
    root = _tree(tmp_path, {"m.py": TWICE_SRC})
    report = _run(root, [_entry(count=2)])
    assert report.unresolved_dynamic_hits == [] and report.stale_exclusions == []
    assert gate.check_ok(report)


def test_cell5_count_three_is_stale(tmp_path):
    root = _tree(tmp_path, {"m.py": TWICE_SRC})
    report = _run(root, [_entry(count=3)])
    assert [(s.function, s.count, s.found) for s in report.stale_exclusions] == [("f", 3, 2)]
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell 6: the same call text elsewhere is not excused
# ---------------------------------------------------------------------------


def test_cell6_same_call_in_another_function_is_not_excused(tmp_path):
    src = BASE_SRC + "\n\ndef g(k):\n    return TABLE[k](1)\n"
    report = _run(_tree(tmp_path, {"m.py": src}), [_entry()])
    assert [(h.function, h.call) for h in report.unresolved_dynamic_hits] == [("g", BASE_CALL)]
    assert report.stale_exclusions == []


def test_cell6_same_call_in_another_file_is_not_excused(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC, "n.py": BASE_SRC})
    report = _run(root, [_entry()])
    assert [(h.file, h.function) for h in report.unresolved_dynamic_hits] == [("n.py", "f")]
    assert report.stale_exclusions == []


# ---------------------------------------------------------------------------
# cell 7: whitespace and line breaks inside the call do not matter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call_text, expected_call",
    [
        ("TABLE[k](1)", "TABLE[k](1)"),
        ("TABLE[k](1)  # a trailing comment stays outside the call", "TABLE[k](1)"),
        ("TABLE[k](1,\n        2)", "TABLE[k](1, 2)"),
        ("TABLE[k](1,   2)", "TABLE[k](1, 2)"),
        ("TABLE[k](1,\t2)", "TABLE[k](1, 2)"),
    ],
)
def test_cell7_whitespace_only_changes_are_still_excused(tmp_path, call_text, expected_call):
    src = f"TABLE = {{}}\n\n\ndef f(k):\n    return {call_text}\n"
    report = _run(_tree(tmp_path, {"m.py": src}), [_entry(call=expected_call)])
    assert report.unresolved_dynamic_hits == [] and report.stale_exclusions == []
    assert gate.check_ok(report)


def test_cell7_the_key_is_the_whole_call_uncut(tmp_path):
    long_args = ", ".join(f"argument_number_{i}" for i in range(40))
    src = f"TABLE = {{}}\n\n\ndef f(k):\n    return TABLE[k](\n        {long_args}\n    )\n"
    report = _run(_tree(tmp_path, {"m.py": src}), [])
    (hit,) = report.dynamic_hits
    assert hit.call == f"TABLE[k]( {long_args} )"
    assert len(hit.call) > 120, "the display snippet is cut at 120; the key must not be"


# ---------------------------------------------------------------------------
# cell 8: the function of a hit
# ---------------------------------------------------------------------------

SCOPES_SRC = (
    "TABLE = {}\n"
    "\n"
    "\n"
    "class Svc:\n"
    "    def go(self, k):\n"
    "        return TABLE[k](1)\n"
    "\n"
    "    class Inner:\n"
    "        def deep(self, k):\n"
    "            return TABLE[k](5)\n"
    "\n"
    "\n"
    "def outer(k):\n"
    "    def inner():\n"
    "        return TABLE[k](3)\n"
    "    return inner\n"
    "\n"
    "\n"
    "async def waits(k):\n"
    "    return TABLE[k](6)\n"
    "\n"
    "\n"
    "TABLE['x'](9)\n"
)


def test_cell8_function_names_each_scope(tmp_path):
    report = _run(_tree(tmp_path, {"m.py": SCOPES_SRC}), [])
    got = {h.call: h.function for h in report.dynamic_hits}
    assert got == {
        "TABLE[k](1)": "Svc.go",
        "TABLE[k](5)": "Svc.Inner.deep",
        "TABLE[k](3)": "outer.inner",
        "TABLE[k](6)": "waits",
        "TABLE['x'](9)": "<module>",
    }


def test_cell8_a_call_in_a_class_body_belongs_to_the_class(tmp_path):
    src = "TABLE = {}\n\n\nclass Cfg:\n    X = TABLE['a'](1)\n"
    (hit,) = _run(_tree(tmp_path, {"m.py": src}), []).dynamic_hits
    assert hit.function == "Cfg"


def test_cell8_a_getattr_bound_outside_a_class_body_and_called_in_it_is_a_hit(tmp_path):
    """The class gives the call its name; it must not hide the assignment around it from the scan."""
    src = (
        "handler = getattr(thing, 'go')\n"
        "class A:\n"
        "    value = handler()\n"
        "def make():\n"
        "    local = getattr(thing, 'go')\n"
        "    class B:\n"
        "        value = local()\n"
        "    return B\n"
    )
    root = _tree(tmp_path, {"m.py": src})
    hits = gate.find_dynamic_dispatch_hits(root)
    assert [(h.shape, h.function, h.call) for h in hits] == [
        ("c", "A", "handler()"), ("c", "make.B", "local()")]


def test_cell8_a_call_before_the_getattr_assignment_is_no_hit(tmp_path):
    src = "def f(o, fn):\n    fn()\n    fn = getattr(o, 'y')\n"
    assert _run(_tree(tmp_path, {"m.py": src}), []).dynamic_hits == []


def test_cell8_two_step_getattr_hit_carries_function_and_call(tmp_path):
    src = "def f(o):\n    fn = getattr(o, 'y', None)\n    other = 1\n    fn()\n"
    (hit,) = _run(_tree(tmp_path, {"m.py": src}), []).dynamic_hits
    assert (hit.shape, hit.function, hit.call, hit.lineno) == ("c", "f", "fn()", 4)


# ---------------------------------------------------------------------------
# cell 9: malformed entries
# ---------------------------------------------------------------------------


def _without(entry: dict, key: str) -> dict:
    return {k: v for k, v in entry.items() if k != key}


MALFORMED = {
    "line_key_only": {"file": "m.py", "line": 5, "reason": "pure dispatch table"},
    "line_key_next_to_the_new_ones": _entry(line=5),
    "no_call": _without(_entry(), "call"),
    "no_function": _without(_entry(), "function"),
    "no_file": _without(_entry(), "file"),
    "no_reason": _without(_entry(), "reason"),
    "unknown_key": _entry(why="because"),
    "count_zero": _entry(count=0),
    "count_negative": _entry(count=-1),
    "count_true": _entry(count=True),
    "count_string": _entry(count="1"),
    "count_float": _entry(count=1.5),
    "empty_reason": _entry(reason=""),
    "blank_reason": _entry(reason="   "),
    "placeholder_reason": _entry(reason=PLACEHOLDER),
    "empty_call": _entry(call=""),
    "zero_emit_file_not_a_bool": _entry(zero_emit_file="yes"),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_cell9_malformed_entry_is_named_and_excuses_nothing(tmp_path, name):
    root = _tree(tmp_path, {"m.py": BASE_SRC})
    report = _run(root, [MALFORMED[name]])

    assert len(report.malformed_exclusions) == 1, report.malformed_exclusions
    if "file" in MALFORMED[name]:
        assert "m.py" in report.malformed_exclusions[0]
    assert [(h.function, h.call) for h in report.unresolved_dynamic_hits] == [("f", BASE_CALL)]
    assert report.stale_exclusions == []
    assert not gate.check_ok(report)


def test_cell9_line_key_message_says_what_to_write_instead(tmp_path):
    report = _run(_tree(tmp_path, {"m.py": BASE_SRC}), [MALFORMED["line_key_only"]])
    msg = report.malformed_exclusions[0]
    assert "line" in msg and "function" in msg and "call" in msg


def test_cell9_duplicate_entries_are_both_named_and_excuse_nothing(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC})
    report = _run(root, [_entry(), _entry(reason="the same call, again")])

    assert len(report.malformed_exclusions) == 2
    assert all("duplicate" in m for m in report.malformed_exclusions)
    assert [h.function for h in report.unresolved_dynamic_hits] == ["f"]
    assert not gate.check_ok(report)


def test_cell9_exclusion_block_that_is_not_a_list_is_named(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC})
    manifest = _manifest([])
    manifest["telemetry"]["dynamic_dispatch_exclusions"] = {"file": "m.py"}
    report = gate.run_gate(root, manifest)
    assert report.malformed_exclusions and not gate.check_ok(report)


def test_cell9_entry_that_is_not_an_object_is_named(tmp_path):
    report = _run(_tree(tmp_path, {"m.py": BASE_SRC}), ["m.py:5"])
    assert len(report.malformed_exclusions) == 1 and not gate.check_ok(report)


def test_cell9_valid_extras_are_accepted(tmp_path):
    root = _tree(tmp_path, {"m.py": BASE_SRC})
    report = _run(root, [_entry(count=1, zero_emit_file=True)])
    assert report.malformed_exclusions == [] and gate.check_ok(report)


def test_cell9_a_malformed_entry_alone_fails_the_check(tmp_path):
    """No dynamic call in the tree, so nothing but the bad entry can fail it."""
    report = _run(_tree(tmp_path, {"m.py": "X = 1\n"}), [{"file": "m.py", "line": 1, "reason": "why"}])
    assert (report.unresolved_dynamic_hits, report.stale_exclusions) == ([], [])
    assert len(report.malformed_exclusions) == 1
    assert not gate.check_ok(report)


def test_cell9_a_bad_entry_does_not_spoil_a_good_one(tmp_path):
    src = BASE_SRC + "\n\ndef g(k):\n    return OTHER[k](2)\n"
    good, bad = _entry(), _entry(function="g", call="OTHER[k](2)", count=0)
    report = _run(_tree(tmp_path, {"m.py": src}), [good, bad])
    assert [h.function for h in report.unresolved_dynamic_hits] == ["g"]
    assert len(report.malformed_exclusions) == 1


# ---------------------------------------------------------------------------
# cell 10: the real tree
# ---------------------------------------------------------------------------


def test_cell10_real_tree_has_no_stale_malformed_or_unresolved():
    report = gate.run_gate(_real_src_root(), _real_manifest())
    assert report.unresolved_dynamic_hits == []
    assert report.stale_exclusions == []
    assert report.malformed_exclusions == []
    assert gate.check_ok(report)


def test_cell10_each_real_entry_matches_exactly_its_count():
    manifest = _real_manifest()
    report = gate.run_gate(_real_src_root(), manifest)
    entries = manifest["telemetry"]["dynamic_dispatch_exclusions"]
    assert entries
    live: dict = {}
    for h in report.dynamic_hits:
        live[(h.file, h.function, h.call)] = live.get((h.file, h.function, h.call), 0) + 1
    for e in entries:
        assert "line" not in e, e
        key = (e["file"], e["function"], e["call"])
        assert live.get(key, 0) == e.get("count", 1), key
    assert set(live) == {(e["file"], e["function"], e["call"]) for e in entries}


def test_cell10_zero_emit_message_names_file_and_function_not_a_line(tmp_path):
    src = "import emitter\n\n\ndef f(k):\n    emitter.emit('x', 1, {})\n    return TABLE[k](1)\n"
    root = _tree(tmp_path, {"m.py": src})
    report = _run(root, [_entry(zero_emit_file=True)])
    (msg,) = report.zero_emit_violations
    assert "m.py" in msg and "f" in msg and "m.py:" not in msg
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell 11: the transport
# ---------------------------------------------------------------------------


def test_cell11_transport_matches_exactly_one_site_in_the_real_tree():
    sites = gate.find_emit_call_sites(_real_src_root())
    transport = [s for s in sites if s.is_transport_exclusion()]
    assert len(transport) == 1
    assert (transport[0].file, transport[0].enclosing) == (
        gate.TRANSPORT_EXCLUSION_FILE,
        gate.TRANSPORT_EXCLUSION_FUNCTION,
    )
    assert transport[0] not in gate.declarable_sites(sites)


def test_cell11_blank_lines_above_the_transport_change_nothing(tmp_path):
    with open(os.path.join(_real_src_root(), gate.TRANSPORT_EXCLUSION_FILE), encoding="utf-8") as fh:
        text = fh.read()
    plain = _tree(tmp_path / "plain", {gate.TRANSPORT_EXCLUSION_FILE: text})
    shifted = _tree(tmp_path / "shifted", {gate.TRANSPORT_EXCLUSION_FILE: "\n" * 10 + text})
    a = [s for s in gate.find_emit_call_sites(plain) if s.is_transport_exclusion()]
    b = [s for s in gate.find_emit_call_sites(shifted) if s.is_transport_exclusion()]
    assert len(a) == len(b) == 1
    assert b[0].lineno == a[0].lineno + 10


def test_cell11_a_second_emit_call_in_another_function_is_not_excluded(tmp_path):
    call = gate.TRANSPORT_EXCLUSION_CALL
    src = (
        "emitter = None\n\n\n"
        "def emit_if_initialized(event_type, level, data):\n"
        f"    return {call}\n\n\n"
        "def other_function(event_type, level, data):\n"
        f"    return {call}\n"
    )
    root = _tree(tmp_path, {gate.TRANSPORT_EXCLUSION_FILE: src})
    sites = gate.find_emit_call_sites(root)
    assert len(sites) == 2
    excluded = [s for s in sites if s.is_transport_exclusion()]
    assert [s.enclosing for s in excluded] == ["emit_if_initialized"]
    assert [s.enclosing for s in gate.declarable_sites(sites)] == ["other_function"]


def test_cell11_same_function_name_in_another_file_is_not_the_transport(tmp_path):
    call = gate.TRANSPORT_EXCLUSION_CALL
    src = f"emitter = None\n\n\ndef emit_if_initialized(event_type, level, data):\n    return {call}\n"
    root = _tree(tmp_path, {"elsewhere.py": src})
    (site,) = gate.find_emit_call_sites(root)
    assert not site.is_transport_exclusion()


def test_cell11_a_different_call_in_the_transport_function_is_not_excluded(tmp_path):
    src = (
        "emitter = None\n\n\n"
        "def emit_if_initialized(event_type, level, data):\n"
        "    return emitter.emit(event_type, level, data, site='x.y')\n"
    )
    root = _tree(tmp_path, {gate.TRANSPORT_EXCLUSION_FILE: src})
    (site,) = gate.find_emit_call_sites(root)
    assert not site.is_transport_exclusion()


# ---------------------------------------------------------------------------
# cell 12: the entry the gate prints, once it has a reason, makes the gate pass
# ---------------------------------------------------------------------------


def _setup_cli(tmp_path, src: str, entries):
    root = _tree(tmp_path / "src", {"m.py": src})
    mpath = tmp_path / "tiers.json"
    mpath.write_text(json.dumps(_manifest(entries)), encoding="utf-8")
    return root, mpath


def test_cell12_printed_entry_with_a_real_reason_passes(tmp_path):
    root, mpath = _setup_cli(tmp_path, BASE_SRC, [])
    first = _cli("--check", "--manifest", str(mpath), "--src-root", root)
    assert first.returncode == 1
    (pasted,) = _pasted_entries(first.stderr)
    assert pasted["reason"] == PLACEHOLDER
    assert (pasted["file"], pasted["function"], pasted["call"]) == ("m.py", "f", BASE_CALL)
    assert "line" not in pasted
    assert "m.py:5 f" in first.stderr

    # the placeholder itself is refused ...
    mpath.write_text(json.dumps(_manifest([pasted])), encoding="utf-8")
    assert _cli("--check", "--manifest", str(mpath), "--src-root", root).returncode == 1
    # ... a real reason is accepted
    pasted["reason"] = "pure dispatch table, never reaches a declared site"
    mpath.write_text(json.dumps(_manifest([pasted])), encoding="utf-8")
    second = _cli("--check", "--manifest", str(mpath), "--src-root", root)
    assert second.returncode == 0, second.stderr


def test_cell12_printed_entry_carries_count_for_repeated_calls(tmp_path):
    root, mpath = _setup_cli(tmp_path, TWICE_SRC, [])
    first = _cli("--check", "--manifest", str(mpath), "--src-root", root)
    (pasted,) = _pasted_entries(first.stderr)
    assert pasted["count"] == 2
    pasted["reason"] = "pure dispatch table"
    mpath.write_text(json.dumps(_manifest([pasted])), encoding="utf-8")
    assert _cli("--check", "--manifest", str(mpath), "--src-root", root).returncode == 0


def test_cell12_report_prints_file_line_and_function(tmp_path):
    root, mpath = _setup_cli(tmp_path, BASE_SRC, [_entry()])
    res = _cli("--report", "--manifest", str(mpath), "--src-root", root)
    assert res.returncode == 0
    assert "m.py:5 f" in res.stdout
    assert "excluded" in res.stdout


def test_cell12_check_names_a_malformed_entry_and_exits_one(tmp_path):
    root, mpath = _setup_cli(tmp_path, BASE_SRC, [MALFORMED["line_key_only"]])
    res = _cli("--check", "--manifest", str(mpath), "--src-root", root)
    assert res.returncode == 1
    assert "m.py" in res.stderr and "malformed" in res.stderr.lower()
