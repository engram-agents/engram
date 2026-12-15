"""The nightly checks out dev with FULL history (issue 5243).

Contract.

C1. Every `actions/checkout` step in nightly.yml, in every job, carries
    `with: fetch-depth: 0` (the YAML int 0 or the string "0"; nothing else).
C2. The check rejects a missing line, any positive depth (1, "1", 2, ...), and
    a fetch-depth that is not under the checkout step's own `with:` (under
    `env:`, at step level, or on another step). The failure message names the
    job and the value read.
C3. Nothing here asserts anything about tests.yml. The ruling leaves it for
    #4697: with full history it would compare a release candidate with itself.

Why: pinned-commit and pinned-tag tests skip in a shallow clone, so a depth-1
nightly never ran them. The parse takes the workflow TEXT, so the mutant cells
run it on altered text and never edit the real file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "nightly.yml"

_MISSING = object()
_CHECKOUT_REF = "          ref: dev\n"
_SETUP_PY = "        uses: actions/setup-python@v5\n        with:\n"


def check_full_history(text: str) -> None:
    """Raise AssertionError unless every checkout in `text` fetches full history."""
    wf = yaml.safe_load(text)
    found = 0
    for job_name, job in wf["jobs"].items():
        for step in job.get("steps", []):
            if not str(step.get("uses", "")).startswith("actions/checkout@"):
                continue
            found += 1
            value = (step.get("with") or {}).get("fetch-depth", _MISSING)
            # bool is an int subclass: `False == 0`, and it is not a depth.
            ok = (isinstance(value, int) and not isinstance(value, bool) and value == 0) or (
                isinstance(value, str) and value == "0"
            )
            shown = "<absent>" if value is _MISSING else repr(value)
            assert ok, (
                f"job {job_name!r}: checkout must carry `fetch-depth: 0` under `with:`, got {shown}"
            )
    assert found, "nightly.yml has no checkout step; the suite has no source to test"


def _base_text() -> str:
    """The real file with any fetch-depth line removed from the checkout."""
    text = WORKFLOW.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines(keepends=True) if ln.strip() != "fetch-depth: 0"]
    base = "".join(lines)
    assert base.count(_CHECKOUT_REF) == 1, "anchor `ref: dev` is not unique; fix the test"
    assert base.count(_SETUP_PY) == 1, "anchor setup-python step is not unique; fix the test"
    return base


def _after_ref(extra: str) -> str:
    return _base_text().replace(_CHECKOUT_REF, _CHECKOUT_REF + extra)


MUTANTS = {
    "line-removed": lambda: _base_text(),
    "depth-1-int": lambda: _after_ref("          fetch-depth: 1\n"),
    "depth-1-str": lambda: _after_ref('          fetch-depth: "1"\n'),
    "depth-2": lambda: _after_ref("          fetch-depth: 2\n"),
    "depth-50": lambda: _after_ref("          fetch-depth: 50\n"),
    "depth-false": lambda: _after_ref("          fetch-depth: false\n"),
    "depth-empty": lambda: _after_ref("          fetch-depth:\n"),
    "under-env": lambda: _base_text().replace(
        "      - uses: actions/checkout@v4\n        with:\n",
        "      - uses: actions/checkout@v4\n        env:\n          fetch-depth: 0\n        with:\n",
    ),
    "step-level": lambda: _base_text().replace(
        "      - uses: actions/checkout@v4\n        with:\n",
        "      - uses: actions/checkout@v4\n        fetch-depth: 0\n        with:\n",
    ),
    "on-other-step": lambda: _base_text().replace(_SETUP_PY, _SETUP_PY + "          fetch-depth: 0\n"),
}

# Spellings that must be accepted (the ruling: int 0 or string "0").
GOOD = {
    "int-0": "          fetch-depth: 0\n",
    "str-0-double": '          fetch-depth: "0"\n',
    "str-0-single": "          fetch-depth: '0'\n",
}


def test_real_nightly_checkout_has_full_history():
    """Control: the real file is accepted."""
    check_full_history(WORKFLOW.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(GOOD))
def test_accepts_the_two_zero_spellings(name):
    check_full_history(_after_ref(GOOD[name]))


@pytest.mark.parametrize("name", sorted(MUTANTS))
def test_rejects_mutant(name):
    mutant = MUTANTS[name]()
    assert mutant != WORKFLOW.read_text(encoding="utf-8") or name == "line-removed"
    with pytest.raises(AssertionError) as exc:
        check_full_history(mutant)
    assert "job 'pytest'" in str(exc.value)


@pytest.mark.parametrize(
    "name,shown",
    [
        ("line-removed", "<absent>"),
        ("depth-1-int", "1"),
        ("depth-1-str", "'1'"),
        ("depth-2", "2"),
    ],
)
def test_failure_message_names_the_value_read(name, shown):
    with pytest.raises(AssertionError) as exc:
        check_full_history(MUTANTS[name]())
    assert f"got {shown}" in str(exc.value)


def test_no_checkout_at_all_is_rejected():
    text = _base_text().replace("uses: actions/checkout@v4", "run: echo no-checkout")
    with pytest.raises(AssertionError, match="no checkout step"):
        check_full_history(text)
