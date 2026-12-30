"""The telemetry gate fails when its transport call matches no site (issue 5536).

The transport call in engram_log_emitter.py is the one emit call the gate
leaves out of its population. It is named by file, function and call text.
If someone rewords it, nothing matches, and the call would silently join the
population. `--check` must then say so and exit 1.

Cells a to g below:
  a. a reworded transport call (a trailing comma) fails `--check`
  b. the call twice in the same function fails `--check`
  c. the emitter file deleted, manifest unchanged, fails `--check`
  d. a synthetic tree and manifest without the emitter stay valid
  e. the real tree has exactly one match and `--check` passes
  f. the emitter file in the tree is enough: the manifest need not name it
  g. the emitter file renamed or moved, manifest updated, still fails `--check`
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


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _real_src_root() -> str:
    return gate.source_root(gate.load_manifest(), gate.REPO_ROOT)


def _copy_real_tree(tmp_path) -> str:
    dest = str(tmp_path / "engram")
    shutil.copytree(_real_src_root(), dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def _edit_emitter(root: str, old: str, new: str) -> None:
    path = os.path.join(root, EMITTER)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert text.count(old) == 1, "the real emitter no longer has the call text this cell edits"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text.replace(old, new))


def _cli(*args):
    return subprocess.run([sys.executable, GATE_PATH, *args], capture_output=True, text=True)


def _check_copy(root: str):
    return _cli("--report", "--check", "--manifest", gate.MANIFEST_PATH, "--src-root", root)


# ---------------------------------------------------------------------------
# cell a: the call is reworded
# ---------------------------------------------------------------------------


def test_cella_trailing_comma_in_the_transport_call_fails_check_and_prints_live_text(tmp_path):
    root = _copy_real_tree(tmp_path)
    reworded = CALL[:-1] + ",)"
    _edit_emitter(root, CALL, reworded)
    res = _check_copy(root)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "transport" in res.stderr.lower()
    assert "found 0" in res.stderr
    # the live text of the call that now stands in the function, to copy from
    assert reworded in res.stderr
    assert reworded in res.stdout, "--report shows it too"
    assert res.stdout.count("Transport exclusion: found") == 1, "said once"
    # the constants to compare with
    assert EMITTER in res.stderr
    assert gate.TRANSPORT_EXCLUSION_FUNCTION in res.stderr
    assert CALL in res.stderr


def test_cella_report_run_gate_counts_zero_matches_and_requires_one(tmp_path):
    root = _copy_real_tree(tmp_path)
    _edit_emitter(root, CALL, CALL[:-1] + ",)")
    report = gate.run_gate(root, gate.load_manifest())
    assert report.transport_matches == []
    assert report.transport_required is True
    assert not gate.check_ok(report)
    # only the calls of the transport function, none from elsewhere in the tree
    assert len(report.transport_live_calls) == 1, report.transport_live_calls
    assert report.transport_live_calls[0].endswith(CALL[:-1] + ",)")


# ---------------------------------------------------------------------------
# cell b: the call twice in the same function
# ---------------------------------------------------------------------------


def test_cellb_call_twice_in_the_same_function_fails_check_and_names_both_places(tmp_path):
    root = _copy_real_tree(tmp_path)
    line = "    return " + CALL + "\n"
    _edit_emitter(root, line, "    " + CALL + "\n" + line)
    res = _check_copy(root)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "found 2" in res.stderr
    places = [t.rstrip(",") for t in res.stderr.split() if t.startswith(EMITTER + ":")]
    assert len(set(places)) == 2, res.stderr
    report = gate.run_gate(root, gate.load_manifest())
    assert len(report.transport_matches) == 2
    assert all(m.startswith(EMITTER + ":") for m in report.transport_matches)


# ---------------------------------------------------------------------------
# cell c: the emitter file is gone, the manifest still names it
# ---------------------------------------------------------------------------


def test_cellc_emitter_deleted_with_manifest_unchanged_fails_check(tmp_path):
    root = _copy_real_tree(tmp_path)
    os.remove(os.path.join(root, EMITTER))
    res = _check_copy(root)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "found 0" in res.stderr
    assert "No emit call in any function named" in res.stderr
    report = gate.run_gate(root, gate.load_manifest())
    assert report.transport_required is True
    assert report.transport_matches == []


# ---------------------------------------------------------------------------
# cell f: the emitter file is in the tree, the manifest does not name it
# ---------------------------------------------------------------------------


def test_cellf_emitter_in_the_tree_is_required_even_when_the_manifest_does_not_name_it(tmp_path):
    root = _copy_real_tree(tmp_path)
    _edit_emitter(root, CALL, CALL[:-1] + ",)")
    manifest = gate.load_manifest()
    manifest["mechanisms"] = [e for e in manifest["mechanisms"] if e.get("path") != EMITTER]
    report = gate.run_gate(root, manifest)
    assert report.transport_required is True
    assert report.transport_matches == []
    assert not gate.check_ok(report)


def test_cellf_emitter_file_without_the_call_is_required_too(tmp_path):
    """Only the file is left to go by: no such call anywhere, no name in the manifest."""
    root = _copy_real_tree(tmp_path)
    _edit_emitter(root, "    return " + CALL + "\n", "    return None\n")
    manifest = gate.load_manifest()
    manifest["mechanisms"] = [e for e in manifest["mechanisms"] if e.get("path") != EMITTER]
    report = gate.run_gate(root, manifest)
    assert report.transport_live_calls == []
    assert report.transport_required is True
    assert not gate.check_ok(report)


# ---------------------------------------------------------------------------
# cell g: the emitter is renamed or moved, and the manifest follows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("new_path", ["engram_log_emitter2.py", "sub/engram_log_emitter.py"])
def test_cellg_renamed_emitter_with_an_updated_manifest_fails_and_names_the_new_place(tmp_path, new_path):
    root = _copy_real_tree(tmp_path)
    os.makedirs(os.path.dirname(os.path.join(root, new_path)), exist_ok=True)
    shutil.move(os.path.join(root, EMITTER), os.path.join(root, new_path))
    manifest = gate.load_manifest()
    named = [e for e in manifest["mechanisms"] if e.get("path") == EMITTER]
    assert named, "the real manifest names the emitter by path"
    for entry in named:
        entry["path"] = new_path
    report = gate.run_gate(root, manifest)
    assert report.transport_matches == []
    assert report.transport_required is True
    assert not gate.check_ok(report)
    assert len(report.transport_live_calls) == 1
    assert report.transport_live_calls[0].startswith(new_path + ":")
    assert report.transport_live_calls[0].endswith(CALL)


# ---------------------------------------------------------------------------
# cell d: a synthetic tree without the emitter stays valid
# ---------------------------------------------------------------------------


def test_celld_synthetic_tree_and_manifest_without_the_emitter_stay_valid(tmp_path):
    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    manifest = {"source_root": ".", "mechanisms": [{"path": "m.py", "tier": "essential"}]}
    report = gate.run_gate(str(tmp_path), manifest)
    assert report.transport_required is False
    assert report.transport_matches == []
    assert gate.check_ok(report)


def test_celld_an_ordinary_emit_call_does_not_ask_for_the_transport(tmp_path):
    (tmp_path / "m.py").write_text(
        'def f():\n    emit_if_initialized("e", "info", {}, site="m.f")\n', encoding="utf-8")
    report = gate.run_gate(str(tmp_path), {"source_root": ".", "mechanisms": [{"path": "m.py", "tier": "essential"}]})
    assert report.L == {"m.f"}, "the call is seen"
    assert report.transport_required is False
    assert gate.transport_ok(report)


# ---------------------------------------------------------------------------
# cell e: the real tree
# ---------------------------------------------------------------------------


def test_celle_real_tree_has_exactly_one_match_and_check_exits_zero():
    report = gate.run_gate(_real_src_root(), gate.load_manifest())
    assert report.transport_required is True
    assert len(report.transport_matches) == 1
    assert report.transport_matches[0].startswith(EMITTER + ":")
    assert gate.check_ok(report)
    res = _cli("--check")
    assert res.returncode == 0, res.stdout + res.stderr


def test_celle_report_prints_the_count_and_the_place():
    res = _cli("--report")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Transport exclusion" in res.stdout
    assert "found 1" in res.stdout
    assert EMITTER + ":" in res.stdout
