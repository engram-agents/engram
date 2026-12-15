"""The compaction mod's continuation prefix has ONE source (part of #4426).

The prefix and the sentence template are read out of the mod's TypeScript source by regex (never copied
into this file) and checked against BOTH prompt-time hooks' real `_NON_HUMAN_PREFIXES`, so a change to the
prefix in the mod alone, or in one hook alone, turns this red.

A pin that pulls a constant out of source by pattern passes VACUOUSLY when the constant is renamed, moved or
computed. So the extractors below RAISE (a plain AssertionError naming the constant) on no match, on more than
one match, and on a value that is not one non-empty string literal; they never return an empty string or a default.
"""
import importlib.util
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SRC = ROOT / "tools" / "mods" / "engram-compaction" / "hooks" / "compaction.ts"
# Mutation hook: point the pin at a scratch COPY of the TypeScript file (never edit the real one).
MOD_SRC = Path(os.environ.get("ENGRAM_COMPACTION_TS_UNDER_TEST", _DEFAULT_SRC))
HOOKS = ROOT / "src" / "engram" / "hooks" / "claude"
OUTCOMES = ("compacted", "vetoed", "refused", "not attempted")


def _ts_constant(name: str, src: str) -> str:
    """The value of `export const NAME = '<one non-empty string literal>'` in `src`; else an AssertionError naming NAME."""
    found = list(re.finditer(r"\bexport const " + re.escape(name) + r"\b", src))
    assert found, f"could not find `export const {name}` in the TypeScript source"
    assert len(found) == 1, f"`export const {name}` is declared {len(found)} times; expected exactly one"
    m = re.compile(r"\s*(?::\s*[A-Za-z_][\w<>\[\]| ]*)?=\s*'((?:[^'\\\n]|\\.)*)'[ \t]*(?=\n|$)").match(src, found[0].end())
    assert m, f"`export const {name}` is not one plain string literal (renamed, concatenated or computed?)"
    assert m.group(1) != "", f"`export const {name}` is an empty literal"
    return m.group(1)


def _checked_prefixes(mod, label: str):
    """`mod._NON_HUMAN_PREFIXES`, or an AssertionError when it is missing, empty, or not a tuple of non-empty strings."""
    assert hasattr(mod, "_NON_HUMAN_PREFIXES"), f"{label} has no _NON_HUMAN_PREFIXES"
    prefixes = mod._NON_HUMAN_PREFIXES
    assert isinstance(prefixes, tuple) and prefixes, f"{label}: _NON_HUMAN_PREFIXES is not a non-empty tuple"
    assert all(isinstance(p, str) and p for p in prefixes), f"{label}: _NON_HUMAN_PREFIXES holds a non-string or empty entry"
    return prefixes


def _hook_prefixes(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return _checked_prefixes(mod, path.name)


def _load(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, HOOKS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _checked_prefixes(mod, filename)
    return mod


deference = _load("engram-deference-detector-prompt.py", "continuation_prefix_deference_4426")
time_bar = _load("engram-time-bar-hook.py", "continuation_prefix_time_bar_4426")

_SRC = MOD_SRC.read_text()
PREFIX = _ts_constant("CONTINUATION_PREFIX", _SRC)
BODY = _ts_constant("CONTINUATION_BODY", _SRC)
TEXTS = [PREFIX + BODY.replace("{outcome}", o) for o in OUTCOMES]


def test_prefix_read_from_the_mod_is_the_expected_shape():
    assert PREFIX.startswith("engram-compaction continuation:")
    assert "{outcome}" in BODY


@pytest.mark.parametrize("hook", [deference, time_bar], ids=["deference", "time_bar"])
def test_prefix_is_a_member_of_the_hook_list(hook):
    stripped = PREFIX.strip()
    assert stripped in hook._NON_HUMAN_PREFIXES, (
        f"{stripped!r} (from compaction.ts) is not in {hook.__name__}._NON_HUMAN_PREFIXES"
    )


@pytest.mark.parametrize("text", TEXTS)
def test_each_text_is_non_human_in_both_hooks_with_no_prompt_source(text, tmp_path):
    assert deference._is_cron_prompt(text, str(tmp_path / "loop-mode.json")) is True
    assert time_bar._is_human_prompt({"prompt": text}) is False


def test_a_person_quoting_the_prefix_mid_text_stays_human():
    assert time_bar._is_human_prompt({"prompt": "what is " + PREFIX + "about?"}) is True


# ---- the extractor must fail loudly, never pass vacuously (R2) ----

_GOOD = "export const CONTINUATION_PREFIX = 'engram-compaction continuation: '\n"


def test_extractor_reads_a_plain_literal():
    assert _ts_constant("CONTINUATION_PREFIX", _GOOD) == "engram-compaction continuation: "


def test_extractor_reads_a_literal_on_the_next_line():
    src = "export const CONTINUATION_BODY =\n  'the body'\n"
    assert _ts_constant("CONTINUATION_BODY", src) == "the body"


@pytest.mark.parametrize(
    "src",
    [
        "export const CONTINUATION_PREFIX_RENAMED = 'engram-compaction continuation: '\n",
        "const CONTINUATION_PREFIX = 'engram-compaction continuation: '\n",
        "export const CONTINUATION_PREFIX = 'engram-compaction ' + 'continuation: '\n",
        "export const CONTINUATION_PREFIX = makePrefix()\n",
        "export const CONTINUATION_PREFIX = `engram-compaction continuation: `\n",
        "export const CONTINUATION_PREFIX = 'a'\nexport const CONTINUATION_PREFIX = 'b'\n",
        "export const CONTINUATION_PREFIX = ''\n",
        "",
    ],
    ids=["renamed", "not-exported", "concatenation", "computed", "template", "twice", "empty-literal", "empty-source"],
)
def test_extractor_raises_and_names_the_constant(src):
    with pytest.raises(AssertionError, match="CONTINUATION_PREFIX"):
        _ts_constant("CONTINUATION_PREFIX", src)


# ---- the hook-list loader must fail loudly too (R2c) ----


class _Mod:
    pass


def test_loader_raises_when_the_name_is_missing():
    with pytest.raises(AssertionError, match="_NON_HUMAN_PREFIXES"):
        _checked_prefixes(_Mod(), "synthetic.py")


@pytest.mark.parametrize("bad", [["a:"], "a:", None, (), ("a:", 3), ("",)], ids=["list", "str", "none", "empty", "nonstr", "emptystr"])
def test_loader_raises_when_it_is_not_a_tuple_of_strings(bad):
    m = _Mod()
    m._NON_HUMAN_PREFIXES = bad
    with pytest.raises(AssertionError, match="_NON_HUMAN_PREFIXES"):
        _checked_prefixes(m, "synthetic.py")


def test_loader_accepts_a_tuple_of_strings():
    m = _Mod()
    m._NON_HUMAN_PREFIXES = ("a:", "b:")
    assert _checked_prefixes(m, "synthetic.py") == ("a:", "b:")


def test_hook_prefixes_by_path_raises_on_a_module_without_the_name(tmp_path):
    f = tmp_path / "no_names.py"
    f.write_text("X = 1\n")
    with pytest.raises(AssertionError, match="_NON_HUMAN_PREFIXES"):
        _hook_prefixes(f, "synthetic_no_names_4426")
