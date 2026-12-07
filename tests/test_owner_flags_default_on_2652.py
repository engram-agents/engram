"""#2652: the first default-ON flip. `engramd_owner_flags.DEFAULT_ON` lists keys that are ON when
the config does not say otherwise; the first entry is `store_read_reads_via_owner`.

Contract cells (each builds its own ENGRAM_HOME in tmp_path):
  D1  key absent: listed -> ON, unlisted -> OFF
  D2  explicit true -> ON; explicit false -> OFF, for a listed and an unlisted key
  D3  a present value that is not a JSON boolean -> OFF, for a listed key
  D4  config absent -> defaults apply; config present but unusable -> EVERY key OFF, defaults
      included; config usable with no `engramd` key -> defaults apply
  D5  any_owner_flag_on / owner_flags_on agree with flag_on
  D6  the CLI reports a defaulted key like an explicit one
  R   the same cells against the real shipped list
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO / "src" / "engram" / "engramd_owner_flags.py"

LISTED = "alpha_reads_via_owner"
UNLISTED = "beta_reads_via_owner"
REAL_KEY = "store_read_reads_via_owner"
REAL_OTHER = "surface_reads_via_owner"  # a real flag that is not on the shipped list


def _load_module():
    spec = importlib.util.spec_from_file_location("engramd_owner_flags_under_test_2652", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def eof(monkeypatch):
    """A private copy of the module whose DEFAULT_ON lists exactly LISTED."""
    mod = _load_module()
    monkeypatch.setattr(mod, "DEFAULT_ON", frozenset({LISTED}))
    return mod


@pytest.fixture()
def real():
    """A private copy of the module with the list exactly as shipped."""
    return _load_module()


def _write(home: Path, text: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    p = home / "config.json"
    p.write_text(text, encoding="utf-8")
    return p


def _cfg(home: Path, engramd) -> Path:
    return _write(home, json.dumps({"engramd": engramd}))


# --- the config shapes shared by D4 and D5 ----------------------------------------------------------
# (id, builder(home) -> config path, usable)  usable=False means present but unusable.

def _absent(home):
    home.mkdir(parents=True, exist_ok=True)
    return home / "config.json"


def _malformed(home):
    return _write(home, "{not json")


def _directory(home):
    p = home / "config.json"
    p.mkdir(parents=True)
    return p


def _fifo(home):
    home.mkdir(parents=True)
    p = home / "config.json"
    os.mkfifo(p)
    return p


def _dangling_link(home):
    home.mkdir(parents=True, exist_ok=True)
    p = home / "config.json"
    p.symlink_to(home / "no-such-target.json")
    return p


def _toplevel_list(home):
    return _write(home, "[1, 2]")


def _engramd_string(home):
    return _write(home, json.dumps({"engramd": "yes"}))


def _deeply_nested(home):
    return _write(home, "[" * 200000 + "]" * 200000)


def _no_engramd(home):
    return _write(home, json.dumps({"other": 1}))


def _empty_engramd(home):
    return _cfg(home, {})


def _written_true(home):
    return _cfg(home, {LISTED: True, UNLISTED: True})


def _written_false(home):
    return _cfg(home, {LISTED: False, UNLISTED: False})


def _written_mixed(home):
    return _cfg(home, {LISTED: False, UNLISTED: True})


UNUSABLE = [
    ("malformed", _malformed),
    ("directory", _directory),
    ("fifo", _fifo),
    ("dangling_link", _dangling_link),
    ("toplevel_list", _toplevel_list),
    ("engramd_string", _engramd_string),
    ("deeply_nested", _deeply_nested),
]
DEFAULTS_APPLY = [
    ("absent", _absent),
    ("no_engramd", _no_engramd),
    ("empty_engramd", _empty_engramd),
]
WRITTEN = [
    ("written_true", _written_true),
    ("written_false", _written_false),
    ("written_mixed", _written_mixed),
]


# --- D1 ---------------------------------------------------------------------------------------------

def test_d1_absent_key_listed_is_on_unlisted_is_off(eof, tmp_path):
    cfg = _cfg(tmp_path, {"unrelated": True})
    assert eof.flag_on(LISTED, cfg) is True
    assert eof.flag_on(UNLISTED, cfg) is False


# --- D2 ---------------------------------------------------------------------------------------------

def test_d2_explicit_true_is_on_for_listed_and_unlisted(eof, tmp_path):
    cfg = _cfg(tmp_path, {LISTED: True, UNLISTED: True})
    assert eof.flag_on(LISTED, cfg) is True
    assert eof.flag_on(UNLISTED, cfg) is True


def test_d2_explicit_false_is_off_for_listed_and_unlisted(eof, tmp_path):
    cfg = _cfg(tmp_path, {LISTED: False, UNLISTED: False})
    assert eof.flag_on(LISTED, cfg) is False
    assert eof.flag_on(UNLISTED, cfg) is False


# --- D3 ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, []], ids=repr)
def test_d3_non_boolean_value_is_off_for_a_listed_key(eof, tmp_path, value):
    cfg = _cfg(tmp_path, {LISTED: value})
    assert eof.flag_on(LISTED, cfg) is False


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, []], ids=repr)
def test_d3_non_boolean_value_is_off_for_an_unlisted_key(eof, tmp_path, value):
    cfg = _cfg(tmp_path, {UNLISTED: value})
    assert eof.flag_on(UNLISTED, cfg) is False


# --- D4 ---------------------------------------------------------------------------------------------

def test_d4_config_absent_defaults_apply(eof, tmp_path):
    cfg = _absent(tmp_path)
    assert not cfg.exists()
    assert eof.flag_on(LISTED, cfg) is True
    assert eof.flag_on(UNLISTED, cfg) is False


def test_d4_missing_parent_directory_defaults_apply(eof, tmp_path):
    cfg = tmp_path / "no_such_home" / "config.json"
    assert eof.flag_on(LISTED, cfg) is True


@pytest.mark.parametrize("name,build", UNUSABLE, ids=[n for n, _ in UNUSABLE])
def test_d4_unusable_config_turns_every_key_off(eof, tmp_path, name, build):
    cfg = build(tmp_path / name)
    assert eof.flag_on(LISTED, cfg) is False
    assert eof.flag_on(UNLISTED, cfg) is False
    assert eof.flag_on("anything_reads_via_owner", cfg) is False


def test_d4_unusable_config_even_with_true_written_elsewhere_is_still_a_load_failure(eof, tmp_path):
    # `engramd` is a string, so nothing under it can be read; listed key must NOT fall back to default.
    cfg = _engramd_string(tmp_path)
    assert eof.flag_on(LISTED, cfg) is False


def test_d4_config_without_engramd_key_defaults_apply(eof, tmp_path):
    cfg = _no_engramd(tmp_path)
    assert eof.flag_on(LISTED, cfg) is True
    assert eof.flag_on(UNLISTED, cfg) is False


# --- D5 ---------------------------------------------------------------------------------------------

def test_d5_no_owner_keys_at_all_listed_key_counts(eof, tmp_path):
    cfg = _write(tmp_path, json.dumps({"engramd": {"unrelated": 1}, "x_via_owner": True}))
    assert eof.any_owner_flag_on(cfg) is True
    assert eof.owner_flags_on(cfg) == [LISTED]


def test_d5_listed_key_explicit_false_is_off_in_both(eof, tmp_path):
    cfg = _cfg(tmp_path, {LISTED: False})
    assert eof.any_owner_flag_on(cfg) is False
    assert eof.owner_flags_on(cfg) == []


def test_d5_written_true_and_listed_default_are_both_named_sorted(eof, tmp_path):
    cfg = _cfg(tmp_path, {UNLISTED: True})
    assert eof.owner_flags_on(cfg) == sorted([LISTED, UNLISTED])
    assert eof.any_owner_flag_on(cfg) is True


def test_d5_non_suffix_keys_are_ignored(eof, tmp_path):
    cfg = _cfg(tmp_path, {LISTED: False, "plain_flag": True})
    assert eof.owner_flags_on(cfg) == []
    assert eof.any_owner_flag_on(cfg) is False


ALL_SHAPES = UNUSABLE + DEFAULTS_APPLY + WRITTEN


@pytest.mark.parametrize("name,build", ALL_SHAPES, ids=[n for n, _ in ALL_SHAPES])
def test_d5_any_and_names_agree_with_flag_on_for_every_shape(eof, tmp_path, name, build):
    cfg = build(tmp_path / name)
    # Only regular files are read here: Path.read_text on a FIFO would block.
    keys = {LISTED, UNLISTED, "plain_flag"}
    if Path(cfg).is_file() and name not in ("deeply_nested",):
        try:
            written = json.loads(Path(cfg).read_text(encoding="utf-8"))["engramd"]
            keys |= {k for k in written if isinstance(k, str)}
        except Exception:  # unusable / no engramd: the keys are just the fixed ones
            pass
    keys = {k for k in keys if k.endswith(eof.OWNER_FLAG_SUFFIX)}
    expect_names = sorted(k for k in keys if eof.flag_on(k, cfg))
    assert eof.owner_flags_on(cfg) == expect_names
    assert eof.any_owner_flag_on(cfg) is bool(eof.owner_flags_on(cfg))
    assert eof.any_owner_flag_on(cfg) is any(eof.flag_on(k, cfg) for k in keys)


@pytest.mark.parametrize("name,build", UNUSABLE, ids=[n for n, _ in UNUSABLE])
def test_d5_unusable_config_names_nothing_and_any_is_false(eof, tmp_path, name, build):
    cfg = build(tmp_path / name)
    assert eof.any_owner_flag_on(cfg) is False
    assert eof.owner_flags_on(cfg) == []


@pytest.mark.parametrize("name,build", DEFAULTS_APPLY, ids=[n for n, _ in DEFAULTS_APPLY])
def test_d5_defaults_apply_shapes_name_the_listed_key(eof, tmp_path, name, build):
    cfg = build(tmp_path / name)
    assert eof.any_owner_flag_on(cfg) is True
    assert eof.owner_flags_on(cfg) == [LISTED]


# --- D6: the CLI -------------------------------------------------------------------------------------

def _cli(home: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        [sys.executable, str(MODULE_PATH), str(home), *extra],
        capture_output=True, text=True, env=env, timeout=30,
    )


def test_d6_cli_defaulted_key_bare_form_on_and_names(tmp_path):
    home = tmp_path / "home"
    home.mkdir()  # config absent: the shipped default applies
    bare = _cli(home)
    assert (bare.returncode, bare.stdout) == (0, "on\n")
    names = _cli(home, "--names")
    assert (names.returncode, names.stdout) == (0, REAL_KEY + "\n")


def test_d6_cli_defaulted_key_with_other_engramd_content(tmp_path):
    home = tmp_path / "home"
    _cfg(home, {"unrelated": True})
    assert _cli(home).stdout == "on\n"
    assert _cli(home, "--names").stdout == REAL_KEY + "\n"


def test_d6_cli_explicit_false_prints_off_and_empty_line(tmp_path):
    home = tmp_path / "home"
    _cfg(home, {REAL_KEY: False})
    bare = _cli(home)
    assert (bare.returncode, bare.stdout) == (0, "off\n")
    names = _cli(home, "--names")
    assert (names.returncode, names.stdout) == (0, "\n")


def test_d6_cli_unusable_config_prints_off(tmp_path):
    home = tmp_path / "home"
    _write(home, "{not json")
    assert _cli(home).stdout == "off\n"
    assert _cli(home, "--names").stdout == "\n"


# --- R: the real shipped list -------------------------------------------------------------------------

def test_r_shipped_list_is_exactly_the_first_entry(real):
    assert real.DEFAULT_ON == frozenset({REAL_KEY})


def test_r_real_key_absent_is_on_and_another_real_flag_is_off(real, tmp_path):
    cfg = _cfg(tmp_path, {"unrelated": True})
    assert real.flag_on(REAL_KEY, cfg) is True
    assert real.flag_on(REAL_OTHER, cfg) is False
    assert real.owner_flags_on(cfg) == [REAL_KEY]
    assert real.any_owner_flag_on(cfg) is True


def test_r_real_key_opt_out_and_non_boolean(real, tmp_path):
    assert real.flag_on(REAL_KEY, _cfg(tmp_path / "a", {REAL_KEY: False})) is False
    assert real.flag_on(REAL_KEY, _cfg(tmp_path / "b", {REAL_KEY: "false"})) is False
    assert real.flag_on(REAL_KEY, _cfg(tmp_path / "c", {REAL_KEY: True})) is True


def test_r_real_key_config_absent_on_unusable_off(real, tmp_path):
    assert real.flag_on(REAL_KEY, _absent(tmp_path / "a")) is True
    assert real.flag_on(REAL_KEY, _malformed(tmp_path / "b")) is False
    assert real.flag_on(REAL_KEY, _engramd_string(tmp_path / "c")) is False
    assert real.any_owner_flag_on(_malformed(tmp_path / "d")) is False


# -- only ENOENT is "absent" (reviewer round 1, #2652) --------------------------------------------------------

def test_d4_an_unreadable_config_turns_every_key_off_listed_included(real, tmp_path):
    """EACCES (mode 000) is an open error other than ENOENT: the config exists but cannot be used, so every
    key is OFF, the listed one included. We cannot see an opt-out we cannot read, and must not read it as
    'no opt-out'. Mutation: `except FileNotFoundError` -> `except OSError` in _load_engramd -> the config
    reads as absent, the listed key turns ON -> red."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    p = _write(tmp_path / "h", json.dumps({"engramd": {REAL_KEY: False}}))
    os.chmod(p, 0)
    try:
        assert real.flag_on(REAL_KEY, p) is False
        assert real.owner_flags_on(p) == []
        assert real.any_owner_flag_on(p) is False
    finally:
        os.chmod(p, 0o600)


def test_d4_a_config_path_under_a_regular_file_turns_every_key_off(real, tmp_path):
    """ENOTDIR (a parent that is a regular file) is not ENOENT either: every key OFF, listed included.
    Same mutation as above."""
    parent = tmp_path / "afile"
    parent.write_text("x")
    p = parent / "config.json"
    assert real.flag_on(REAL_KEY, p) is False
    assert real.owner_flags_on(p) == []
    assert real.any_owner_flag_on(p) is False


def test_d4_only_a_missing_file_is_absent_and_the_defaults_then_apply(real, tmp_path):
    """The control for the two cells above: the same shape with the file simply missing IS 'absent'."""
    p = tmp_path / "nohome" / "config.json"
    assert real.flag_on(REAL_KEY, p) is True
    assert real.owner_flags_on(p) == sorted(real.DEFAULT_ON)


# -- the opt-out list a notice names ---------------------------------------------------------------------------

def test_d7_opt_out_keys_are_the_default_on_keys_in_force(real, tmp_path):
    """`default_on_keys_in_force` / CLI `--opt-out`: the listed keys that are ON, from the one list. A listed
    key written false is not named; a written-true key outside the list is not named; an unusable config names
    none."""
    p = _write(tmp_path / "a", json.dumps({"engramd": {REAL_OTHER: True}}))
    assert real.default_on_keys_in_force(p) == sorted(real.DEFAULT_ON)
    p = _write(tmp_path / "b", json.dumps({"engramd": {k: False for k in real.DEFAULT_ON}}))
    assert real.default_on_keys_in_force(p) == []
    assert real.default_on_keys_in_force(tmp_path / "missing" / "config.json") == sorted(real.DEFAULT_ON)
    p = _write(tmp_path / "c", "{ not json")
    assert real.default_on_keys_in_force(p) == []


def test_d7_cli_opt_out_prints_the_keys_in_force(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    r = subprocess.run([sys.executable, str(MODULE_PATH), str(home), "--opt-out"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == REAL_KEY, (r.stdout, r.stderr)
    (home / "config.json").write_text(json.dumps({"engramd": {REAL_KEY: False}}))
    r = subprocess.run([sys.executable, str(MODULE_PATH), str(home), "--opt-out"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "", (r.stdout, r.stderr)


# -- a dangling `config.json` link is present but unreadable: unusable, every key OFF (design owner, round 4) ----

def test_d8_a_dangling_config_link_turns_every_key_off_listed_included(real, tmp_path):
    """open() follows the link and raises FileNotFoundError, which used to read as "absent" (defaults ON). The
    entry exists, so it may hold an opt-out we cannot read: every key OFF. Mutation: drop the `os.lstat` branch
    in `_load_engramd` -> the link reads as absent, the listed key turns ON -> red."""
    p = _dangling_link(tmp_path / "h")
    assert os.path.islink(p) and not os.path.exists(p)
    assert real.owner_flags_on(p) == []
    assert real.flag_on(REAL_KEY, p) is False
    assert real.any_owner_flag_on(p) is False
    assert real.default_on_keys_in_force(p) == []


def test_d8_a_dangling_link_through_the_cli_prints_off(tmp_path):
    home = tmp_path / "h"
    _dangling_link(home)
    r = subprocess.run([sys.executable, str(MODULE_PATH), str(home)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "off", (r.stdout, r.stderr)


def test_d8_a_missing_file_and_a_missing_home_still_give_the_defaults(real, tmp_path):
    (tmp_path / "h").mkdir()
    for p in (tmp_path / "h" / "config.json", tmp_path / "nohome" / "config.json", tmp_path / "a" / "b" / "config.json"):
        assert real.flag_on(REAL_KEY, p) is True, p
        assert real.owner_flags_on(p) == sorted(real.DEFAULT_ON), p


@pytest.mark.parametrize("written,expect", [(False, False), (True, True)], ids=["false", "true"])
def test_d8_a_link_to_a_readable_file_is_followed_as_the_file_is(real, tmp_path, written, expect):
    home = tmp_path / "h"
    home.mkdir()
    target = _write(tmp_path / "elsewhere", json.dumps({"engramd": {REAL_KEY: written}}))
    link = home / "config.json"
    link.symlink_to(target)
    assert real.flag_on(REAL_KEY, link) is expect
    assert real.owner_flags_on(link) == ([REAL_KEY] if expect else [])


def test_d8_a_link_whose_target_dir_is_missing_is_dangling_too(real, tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.json").symlink_to(tmp_path / "gone-dir" / "config.json")
    assert real.owner_flags_on(home / "config.json") == []
