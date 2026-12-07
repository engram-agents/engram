"""The deep-home preflight of tools/install.sh step 1 (#2652, PR 5053 round 2; the design owner's ruling).

The owner flag `store_read_reads_via_owner` is ON by default, so a seat that never opted in is on the owner
path. The owner socket is <ENGRAM_HOME>/run/engramd.sock (17 bytes more than ENGRAM_HOME). A home whose socket
path is over the AF_UNIX limit gets `path_too_long` from every reader at run time, and from step 6 only after
steps 2-5 ran (or never, on a fresh install that skips the count). Step 1 therefore refuses, before anything is
written, when BOTH hold: an owner flag resolves ON for the home (engramd_owner_flags.owner_flags_on over its
config.json, DEFAULT_ON included) and socket_path_too_long_reason(socket_path_for_home(home)) says too long.

Cells:
  P1  deep home, no config (defaults ON): refused at step 1; the text names byte length, limit and the longest
      home allowed, and both remedies; NOTHING under the sandbox was created or changed.
  P2  the same message, asserted piece by piece (separate cells so a mutant that drops one piece names it).
  P3  opt-out: deep home whose config writes every listed key false installs (and a `*_via_owner` key written
      true beside it brings the refusal back).
  P4  short home: unaffected whatever the flags say.
  P5  unusable config on a deep home: every key is OFF, so the preflight passes (the config problem is step 3's).

"Deep" and "short" are computed from the real limit function on THIS platform, never from a byte count.
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1] / "src" / "engram"))
from test_install_sh_4097 import Sandbox  # noqa: E402

import engramd_client as ec  # noqa: E402
import engramd_owner_flags as of  # noqa: E402

LIMIT = ec.SOCKET_PATH_MAX_BYTES
SUFFIX = len("/" + ec.SOCKET_DIR_NAME + "/" + ec.DEFAULT_SOCKET_NAME)  # 17
LONGEST_HOME = LIMIT - SUFFIX
LISTED = sorted(of.DEFAULT_ON)
MARGIN = 10


def _too_long(sb):
    return ec.socket_path_too_long_reason(ec.socket_path_for_home(sb.engram))


def _deep(tmp_path):
    """A Sandbox whose ENGRAM_HOME is MARGIN bytes over the limit on this platform (no venv: nothing under the
    home exists before the run)."""
    probe = Sandbox(tmp_path / "probe", deep_home=True, with_venv=False)
    base = len(os.fsencode(str(ec.socket_path_for_home(probe.engram))))
    pad = max(1, LIMIT + MARGIN - base + len("probe"))  # replace the "probe" dir name by a name of this length
    sb = Sandbox(tmp_path / ("d" * pad), deep_home=True, with_venv=False)
    n = len(os.fsencode(str(ec.socket_path_for_home(sb.engram))))
    assert n >= LIMIT + MARGIN, "premise: the home is over the limit (%d bytes, limit %d)" % (n, LIMIT)
    assert _too_long(sb) is not None
    return sb


@pytest.fixture
def short_base():
    """A short base directory (so a socket path of an exact length can be built under it on any platform)."""
    base = Path(tempfile.mkdtemp(prefix="eg-", dir="/tmp"))
    yield base
    shutil.rmtree(str(base), ignore_errors=True)


def _sized(base, over):
    """A Sandbox whose socket path is exactly LIMIT + over bytes (over=0: the longest that fits)."""
    probe = Sandbox(base / "probe", deep_home=True, with_venv=False)
    n0 = len(os.fsencode(str(ec.socket_path_for_home(probe.engram))))
    pad = LIMIT + over - n0 + len("probe")
    assert pad >= 1, "premise: the base is short enough to build this length"
    sb = Sandbox(base / ("d" * pad), deep_home=True, with_venv=False)
    assert len(os.fsencode(str(ec.socket_path_for_home(sb.engram)))) == LIMIT + over
    return sb


def _short(tmp_path):
    sb = Sandbox(tmp_path / "s")
    assert _too_long(sb) is None, "premise: the short home fits"
    return sb


def _write_config(sb, engramd=None, raw=None):
    sb.engram.mkdir(parents=True, exist_ok=True)
    (sb.engram / "config.json").write_text(raw if raw is not None else json.dumps({"engramd": engramd or {}}))


def _snapshot(*roots):
    seen = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                p = os.path.join(dirpath, name)
                st = os.lstat(p)
                seen[p] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return seen


def _step1_ok(r):
    return any(l.startswith("[step 1]") and " ... ok" in l for l in r.stdout.splitlines())


def _refused_at_step_1(r):
    return r.returncode != 0 and "FAIL: [step 1] preflight" in r.stderr


# -- P1 / P2 ----------------------------------------------------------------------------------------------
def test_p1_deep_home_with_no_config_is_refused_at_step_1_and_nothing_is_written(tmp_path):
    sb = _deep(tmp_path)
    assert not sb.engram.exists()
    before = _snapshot(sb.root, sb.home)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    assert "[step 2]" not in r.stdout and "FAIL: [step 2]" not in r.stderr, r.all
    assert sb.call_lines() == [], "no later step may run: %s" % sb.call_lines()
    assert not sb.engram.exists(), "the data home was created"
    assert not sb.claude_home.exists(), "the Claude home was created"
    assert _snapshot(sb.root, sb.home) == before, "something under the sandbox was created or changed"


def test_p1_the_same_refusal_when_config_exists_without_the_engramd_section(tmp_path):
    sb = _deep(tmp_path)
    _write_config(sb, raw=json.dumps({"install_tier": "dev"}))
    before = _snapshot(sb.root, sb.home)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    assert _snapshot(sb.root, sb.home) == before


def test_p1_a_deep_home_with_an_existing_store_is_refused_before_step_2_too(tmp_path):
    """The upgrade case of the ruling: the refusal must not wait for step 6."""
    sb = _deep(tmp_path)
    sb.make_db(3)
    before = _snapshot(sb.root, sb.home)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    assert "FAIL: [step 6]" not in r.stderr
    assert sb.call_lines() == []
    assert _snapshot(sb.root, sb.home) == before


def test_p2_the_message_names_the_byte_length_the_limit_and_the_longest_home(tmp_path):
    sb = _deep(tmp_path)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    sock = ec.socket_path_for_home(sb.engram)
    n = len(os.fsencode(str(sock)))
    # the limit function's own text, in its form that states the longest home, printed whole
    reason = ec.socket_path_too_long_reason(sock, relative="%s/%s" % (ec.SOCKET_DIR_NAME, ec.DEFAULT_SOCKET_NAME))
    assert reason in r.stderr, "the limit function's own text must be printed whole:\n" + r.stderr
    assert "socket path is %d bytes" % n in r.stderr
    assert "over the %d-byte" % LIMIT in r.stderr
    assert "the longest it can be here is %d" % LONGEST_HOME in r.stderr
    assert LIMIT - SUFFIX == LONGEST_HOME


def test_p2_the_message_names_both_remedies(tmp_path):
    sb = _deep(tmp_path)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    err = r.stderr
    assert "shorten ENGRAM_HOME" in err, err
    assert "write each of those keys false" in err and "config.json" in err and "re-run" in err, err
    for key in LISTED:
        assert key in err, "the listed key %s is not named:\n%s" % (key, err)


def test_p1_the_boundary_exactly_at_the_limit_fits_and_one_byte_over_is_refused(short_base):
    """The limit is the function's, not a number in the shell: a home whose socket path is exactly the limit
    passes, and one byte more is refused (computed from the real limit on this platform)."""
    fits = _sized(short_base / "fit", 0)
    assert _too_long(fits) is None
    r = fits.run("--yes")
    assert _step1_ok(r) and "FAIL: [step 1]" not in r.stderr, r.all
    over = _sized(short_base / "over", 1)
    assert _too_long(over) is not None
    r = over.run("--yes")
    assert _refused_at_step_1(r), r.all


# -- P3 ---------------------------------------------------------------------------------------------------
def test_p3_a_deep_home_that_writes_every_listed_key_false_installs(tmp_path):
    sb = _deep(tmp_path)
    _write_config(sb, {k: False for k in LISTED})
    r = sb.run("--yes")
    assert r.returncode == 0, r.all
    assert _step1_ok(r), r.all
    assert "FAIL" not in r.all


def test_p3_a_written_via_owner_key_that_is_true_beside_the_opt_out_brings_the_refusal_back(tmp_path):
    sb = _deep(tmp_path)
    cfg = {k: False for k in LISTED}
    cfg["future_hook_via_owner"] = True
    _write_config(sb, cfg)
    r = sb.run("--yes")
    assert _refused_at_step_1(r), r.all
    assert "future_hook_via_owner" in r.stderr


def test_p3_a_non_boolean_written_value_is_not_an_opt_out_but_is_not_consent_either(tmp_path):
    """A listed key written "false" (a string) is OFF by the module rule (a written value is never consent), so
    the preflight passes: same rule as every reader, no second copy in the shell."""
    sb = _deep(tmp_path)
    _write_config(sb, {k: "false" for k in LISTED})
    assert of.owner_flags_on(sb.engram / "config.json") == []
    r = sb.run("--yes")
    assert _step1_ok(r), r.all


# -- P4 ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("engramd", [None, "listed-true", "listed-false", "other-true"], ids=lambda x: str(x))
def test_p4_a_short_home_is_unaffected_whatever_the_flags_say(tmp_path, engramd):
    sb = _short(tmp_path)
    if engramd == "listed-true":
        _write_config(sb, {k: True for k in LISTED})
    elif engramd == "listed-false":
        _write_config(sb, {k: False for k in LISTED})
    elif engramd == "other-true":
        _write_config(sb, {"future_hook_via_owner": True})
    r = sb.run("--yes")
    assert r.returncode == 0, r.all
    assert _step1_ok(r), r.all


# -- P5 ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["{not json", "[]", json.dumps({"engramd": 5}), ""],
                         ids=["malformed", "not-an-object", "engramd-not-an-object", "empty-file"])
def test_p5_an_unusable_config_on_a_deep_home_passes_the_preflight(tmp_path, raw):
    sb = _deep(tmp_path)
    _write_config(sb, raw=raw)
    assert of.owner_flags_on(sb.engram / "config.json") == [], "premise: every key resolves OFF"
    r = sb.run("--yes")
    assert _step1_ok(r), r.all
    assert "FAIL: [step 1]" not in r.stderr, r.all


def test_p5_a_config_that_is_a_directory_passes_the_preflight_too(tmp_path):
    sb = _deep(tmp_path)
    (sb.engram / "config.json").mkdir(parents=True)
    assert of.owner_flags_on(sb.engram / "config.json") == []
    r = sb.run("--yes")
    assert "FAIL: [step 1]" not in r.stderr, r.all


def test_p2_a_warning_on_the_helpers_stderr_does_not_reach_the_refusal_message(tmp_path):
    """The refusal reads line 1 (the keys) and line 2 (the text) of the helper's own stdout. A sitecustomize on
    PYTHONPATH makes every python3 the installer starts write a warning line to stderr first; the FAIL line must
    still carry the keys and the limit function's text, and not the warning. Mutation: merge stderr back into
    the captured output (`2>&1`) -> the warning becomes line 1 -> red."""
    sb = _deep(tmp_path)
    noise = tmp_path / "noise"
    noise.mkdir()
    (noise / "sitecustomize.py").write_text("import sys\nsys.stderr.write('NOISE-WARNING from sitecustomize\\n')\n")
    r = sb.run("--yes", env={"PYTHONPATH": str(noise)})
    assert _refused_at_step_1(r), r.all
    assert "NOISE-WARNING" in r.stderr, "premise: the warning was emitted (to the terminal)"
    fail = [l for l in r.stderr.splitlines() if l.startswith("FAIL: [step 1]")]
    assert len(fail) == 1, r.stderr
    assert "NOISE-WARNING" not in fail[0], fail[0]
    assert "The owner flags that resolve ON for this home: %s." % ",".join(LISTED) in fail[0], fail[0]
    assert "socket path is" in fail[0], fail[0]


def test_p5_a_dangling_config_link_passes_the_preflight_like_the_directory_case(tmp_path):
    """A link to a missing target is present but unreadable: every key OFF (the flags module's rule), so the
    deep home is not refused at step 1. Mutation: drop the lstat branch in `_load_engramd` -> the link reads as
    absent, the defaults turn the flag ON, step 1 refuses -> red."""
    sb = _deep(tmp_path)
    sb.engram.mkdir(parents=True)
    (sb.engram / "config.json").symlink_to(sb.engram / "no-such-target.json")
    assert of.owner_flags_on(sb.engram / "config.json") == [], "premise: every key resolves OFF"
    r = sb.run("--yes")
    assert _step1_ok(r), r.all
    assert "FAIL: [step 1]" not in r.stderr, r.all
