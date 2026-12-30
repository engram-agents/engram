"""The telemetry gate fails on an emit call without a plain-string `site` (issue 5545).

An emit call whose `site` is not a plain string constant has no literal for the
gate to read, so it never entered the set L and never reached UNDECLARED. The
gate said CLEAN about an emitter nobody declared. `--check` must now name each
such call and exit 1.

Cells:
  a. no `site` keyword at all
  b. `site` is a variable
  c. `site` is an f-string, with fields and without
  d. `**kwargs` call
  e. other non-plain values: concatenation, bytes, a number, None
  f. positional `site` (6th argument), also when it is a plain string
  g. module level call, class method call
  h. second emit call in the transport function (text differs from the transport call)
  i. `site=""` is a plain string: still UNDECLARED, not an unnamed-site finding
  j. two bad calls give two findings
  k. the CLI exit code and the text of a finding
  l. the real tree is clean and exits 0
  m. controls: a plain-string site is no finding; the self-test arm
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
from tools import telemetry_manifest_gate as gate  # noqa: E402

GATE_PATH = os.path.join(REPO_ROOT, "src", "engram", "tools", "telemetry_manifest_gate.py")
EMITTER = gate.TRANSPORT_EXCLUSION_FILE
CALL = gate.TRANSPORT_EXCLUSION_CALL
MANIFEST = {"source_root": ".", "mechanisms": [{"path": "m.py", "tier": "essential"}]}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _gate_on(tmp_path, source: str):
    (tmp_path / "m.py").write_text(source, encoding="utf-8")
    return gate.run_gate(str(tmp_path), MANIFEST)


def _body(call: str) -> str:
    return f"def f(s, kw):\n    {call}\n"


def _real_src_root() -> str:
    return gate.source_root(gate.load_manifest(), gate.REPO_ROOT)


def _copy_real_tree(tmp_path) -> str:
    dest = str(tmp_path / "engram")
    shutil.copytree(_real_src_root(), dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def _cli(*args):
    return subprocess.run([sys.executable, GATE_PATH, *args], capture_output=True, text=True)


def _check_copy(root: str):
    return _cli("--check", "--manifest", gate.MANIFEST_PATH, "--src-root", root)


# ---------------------------------------------------------------------------
# cells a to e: calls without a plain-string keyword
# ---------------------------------------------------------------------------

NOT_PLAIN = {
    "a_absent": 'emit_if_initialized("e", 1, {})',
    "a_absent_attr": 'emitter.emit("e", 1, {})',
    "b_variable": 'emit_if_initialized("e", 1, {}, site=s)',
    "c_fstring_with_field": 'emit_if_initialized("e", 1, {}, site=f"m.{s}")',
    "c_fstring_no_field": 'emit_if_initialized("e", 1, {}, site=f"m.f")',
    "d_kwargs": 'emit_if_initialized("e", 1, {}, **kw)',
    "e_concatenation": 'emit_if_initialized("e", 1, {}, site="m." + "f")',
    "e_bytes": 'emit_if_initialized("e", 1, {}, site=b"m.f")',
    "e_number": 'emit_if_initialized("e", 1, {}, site=3)',
    "e_none": 'emit_if_initialized("e", 1, {}, site=None)',
    "e_call_result": 'emit_if_initialized("e", 1, {}, site=str(s))',
}


@pytest.mark.parametrize("name", sorted(NOT_PLAIN))
def test_cell_a_to_e_call_without_plain_string_site_is_one_finding_and_fails_check(tmp_path, name):
    report = _gate_on(tmp_path, _body(NOT_PLAIN[name]))
    assert len(report.unnamed_site_calls) == 1, report.unnamed_site_calls
    assert not gate.check_ok(report)
    # it is the only thing wrong: no site literal, so nothing in L
    assert report.L == set() and report.undeclared == set() and report.not_wired == set()


# ---------------------------------------------------------------------------
# cell f: positional site
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("site_arg", ['"m.f"', "s"])
def test_cell_f_positional_site_is_a_finding_even_when_a_plain_string(tmp_path, site_arg):
    report = _gate_on(tmp_path, _body(f'emit_if_initialized("e", 1, {{}}, None, None, {site_arg})'))
    assert len(report.unnamed_site_calls) == 1, report.unnamed_site_calls
    assert "pass site as a keyword" in report.unnamed_site_calls[0]
    assert not gate.check_ok(report)


@pytest.mark.parametrize("args", ['"e", 1, {}, None, None', '*kw, "m.f", 1, 2, 3, 4, 5', '"e", 1, {}, None, None, *kw'])
def test_cell_f_the_position_reason_is_given_only_when_a_sixth_argument_is_in_plain_view(tmp_path, args):
    # five arguments hold no site; behind a star, or in one, the place of the site is not known
    report = _gate_on(tmp_path, _body(f"emit_if_initialized({args})"))
    assert len(report.unnamed_site_calls) == 1, report.unnamed_site_calls
    assert "by position" not in report.unnamed_site_calls[0]
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell g: where the call stands
# ---------------------------------------------------------------------------


def test_cell_g_module_level_call(tmp_path):
    report = _gate_on(tmp_path, 'emit_if_initialized("e", 1, {})\n')
    assert len(report.unnamed_site_calls) == 1
    assert "<module>" in report.unnamed_site_calls[0]
    assert not gate.check_ok(report)


def test_cell_g_class_method_call_names_the_method(tmp_path):
    src = 'class C:\n    def m(self, emitter):\n        emitter.emit("e", 1, {})\n'
    report = _gate_on(tmp_path, src)
    assert len(report.unnamed_site_calls) == 1
    assert "C.m" in report.unnamed_site_calls[0]
    assert not gate.check_ok(report)


PLACES = '''\
x = lambda s: emit("e", 1, {}, site=s)
@deco(emit("e", 2, {}))
def f(a=emit("e", 3, {})):
    y = lambda: emit("e", 4, {})
    def inner():
        emit("e", 5, {})
    [emit("e", 6, {}) for _ in a]
async def g():
    emit("e", 7, {})
class C:
    z = emit("e", 8, {})
if x:
    def h():
        emit("e", 9, {})
'''


def test_cell_g_every_place_a_call_can_stand_is_seen_and_named(tmp_path):
    report = _gate_on(tmp_path, PLACES)
    where = {line.split(": ", 1)[0] for line in report.unnamed_site_calls}
    assert len(report.unnamed_site_calls) == 9, report.unnamed_site_calls
    assert where == {
        "m.py:1 in <module>", "m.py:2 in f", "m.py:3 in f", "m.py:4 in f", "m.py:6 in f.inner",
        "m.py:7 in f", "m.py:9 in g", "m.py:11 in C", "m.py:14 in h",
    }


# ---------------------------------------------------------------------------
# cell h: the transport function
# ---------------------------------------------------------------------------


def _add_second_call_to_transport(root: str) -> None:
    path = os.path.join(root, EMITTER)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    line = "    return " + CALL + "\n"
    assert text.count(line) == 1, "the real emitter no longer has the line this cell edits"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text.replace(line, "    emitter.emit(event_type, level, data)\n" + line))


def test_cell_h_second_call_in_the_transport_function_is_a_finding_and_the_transport_still_matches(tmp_path):
    root = _copy_real_tree(tmp_path)
    _add_second_call_to_transport(root)
    report = gate.run_gate(root, gate.load_manifest())
    assert len(report.transport_matches) == 1, "the transport call itself is still the one left out"
    assert len(report.unnamed_site_calls) == 1, report.unnamed_site_calls
    assert report.unnamed_site_calls[0].startswith(EMITTER + ":")
    assert not gate.check_ok(report)
    res = _check_copy(root)
    assert res.returncode == 1, res.stdout + res.stderr


# ---------------------------------------------------------------------------
# cell i: an empty string is plain
# ---------------------------------------------------------------------------


def test_cell_i_empty_site_string_stays_an_undeclared_finding_not_an_unnamed_one(tmp_path):
    report = _gate_on(tmp_path, _body('emit_if_initialized("e", 1, {}, site="")'))
    assert report.unnamed_site_calls == []
    assert report.undeclared == {""}
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell j: every call is reported
# ---------------------------------------------------------------------------


def test_cell_j_two_bad_calls_give_two_findings_in_one_function(tmp_path):
    src = "def f(s):\n" '    emit_if_initialized("e", 1, {})\n' '    emit_if_initialized("e", 1, {}, site=s)\n'
    report = _gate_on(tmp_path, src)
    assert len(report.unnamed_site_calls) == 2
    assert len(set(report.unnamed_site_calls)) == 2


def test_cell_j_two_bad_calls_in_two_files_give_two_findings(tmp_path):
    (tmp_path / "n.py").write_text(_body('emit_if_initialized("e", 1, {})'), encoding="utf-8")
    report = _gate_on(tmp_path, _body('emit_if_initialized("e", 1, {}, site=s)'))
    assert len(report.unnamed_site_calls) == 2


# ---------------------------------------------------------------------------
# cell k: the CLI
# ---------------------------------------------------------------------------


def test_cell_k_cli_exits_one_and_names_each_call_with_place_function_and_call_text(tmp_path):
    root = _copy_real_tree(tmp_path)
    with open(os.path.join(root, "zz_probe.py"), "w", encoding="utf-8") as fh:
        fh.write(
            "def first(s):\n"
            '    emit_if_initialized("e", 1, {})\n'
            "\n"
            "def second(s):\n"
            '    emit_if_initialized("e", 1, {}, site=s)\n'
        )
    res = _check_copy(root)
    assert res.returncode == 1, res.stdout + res.stderr
    err = res.stderr
    assert err.count("zz_probe.py:2") == 1 and err.count("zz_probe.py:5") == 1, err
    assert 'emit_if_initialized("e", 1, {})' in err
    assert "emit_if_initialized(\"e\", 1, {}, site=s)" in err
    assert "first" in err and "second" in err
    # what to do about it (no exclusion kind exists for such a call)
    assert "plain string" in err
    assert "declared exclusion kind" in err
    # the count in the summary
    assert "without a plain-string site: 2" in err
    assert "telemetry-manifest-gate: FAILED" in err


def test_cell_k_report_prints_a_zero_count_on_the_real_tree():
    res = _cli("--report")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "without a plain-string site: 0" in res.stdout


def test_cell_k_report_prints_the_count_and_the_finding(tmp_path):
    (tmp_path / "zz_probe.py").write_text(_body('emit_if_initialized("e", 1, {})'), encoding="utf-8")
    res = _cli("--report", "--manifest", gate.MANIFEST_PATH, "--src-root", str(tmp_path))
    assert "without a plain-string site: 1" in res.stdout, res.stdout + res.stderr
    assert 'zz_probe.py:2 in f: emit_if_initialized("e", 1, {})' in res.stdout


# ---------------------------------------------------------------------------
# cell l: the real tree
# ---------------------------------------------------------------------------


def test_cell_l_real_tree_has_no_finding_and_check_exits_zero():
    report = gate.run_gate(_real_src_root(), gate.load_manifest())
    assert report.unnamed_site_calls == []
    assert len(gate.declarable_sites(gate.find_emit_call_sites(_real_src_root()))) > 0, "the scan sees calls"
    assert gate.check_ok(report)
    res = _cli("--check")
    assert res.returncode == 0, res.stdout + res.stderr


# ---------------------------------------------------------------------------
# cell m: controls
# ---------------------------------------------------------------------------


def test_cell_m_plain_string_keyword_is_no_finding(tmp_path):
    report = _gate_on(tmp_path, _body('emit_if_initialized("e", 1, {}, site="m.f")'))
    assert report.unnamed_site_calls == []
    assert report.L == {"m.f"}


def test_cell_m_plain_keyword_with_other_keywords_and_a_method_call_is_no_finding(tmp_path):
    src = _body('emitter.emit("e", 1, {}, tool_use_id=s, parent_uuid=None, site="m.f")')
    assert _gate_on(tmp_path, src).unnamed_site_calls == []


def test_cell_m_self_test_passes_on_the_real_code():
    assert gate.self_test() == []


def test_cell_m_self_test_goes_red_when_the_unnamed_site_check_is_removed(monkeypatch):
    monkeypatch.setattr(gate, "unnamed_site_ok", lambda report: True)
    failures = gate.self_test()
    assert any("unnamed" in f.lower() for f in failures), failures
