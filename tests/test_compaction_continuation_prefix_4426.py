"""The compaction mod's continuation prefix has ONE source (part of #4426).

The prefix and the sentence template are read out of the mod's TypeScript source by regex (never copied
into this file) and checked against BOTH prompt-time hooks' real `_NON_HUMAN_PREFIXES`, so a change to the
prefix in the mod alone, or in one hook alone, turns this red.
"""
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MOD_SRC = ROOT / "tools" / "mods" / "engram-compaction" / "hooks" / "compaction.ts"
HOOKS = ROOT / "src" / "engram" / "hooks" / "claude"
OUTCOMES = ("compacted", "vetoed", "refused", "not attempted")


def _load(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, HOOKS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


deference = _load("engram-deference-detector-prompt.py", "continuation_prefix_deference_4426")
time_bar = _load("engram-time-bar-hook.py", "continuation_prefix_time_bar_4426")


def _ts_constant(name: str) -> str:
    src = MOD_SRC.read_text()
    m = re.search(r"export const " + name + r"\s*=\s*\n?\s*'([^'\n]*)'", src)
    assert m, f"could not read {name} out of compaction.ts"
    return m.group(1)


PREFIX = _ts_constant("CONTINUATION_PREFIX")
BODY = _ts_constant("CONTINUATION_BODY")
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
