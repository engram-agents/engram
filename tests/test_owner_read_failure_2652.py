"""#2652 (design owner's ruling on PR 5053): `_owner_read.failure()` gives an Unavailable `path_too_long` its own
remedy. No owner can listen on a path that cannot be addressed (and an owner under a shorter spelling of the
same home may be live), so "start the owner" cannot help; the text matches the snapshot and write paths of the
same file: shorten ENGRAM_HOME, or set engramd.<key> to false. Every other Unavailable keeps "start the owner"
and, like every refusal here, names the opt-out for the reader's own key.
"""

import sys
from pathlib import Path

import importlib.util

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"
sys.path.append(str(SRC))

import engramd_client as client  # noqa: E402


def _load_owner_read():
    """This checkout's _owner_read.py by path, as a private copy: the name `tools` is shared by two packages
    in this suite (#2565), so an import by package name can return another tree's copy."""
    spec = importlib.util.spec_from_file_location("_owner_read_under_test_2652", SRC / "tools" / "_owner_read.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # a dataclass resolves its own module by name
    spec.loader.exec_module(mod)
    return mod


orr = _load_owner_read()


class _Err(Exception):
    pass


def _spec(tmp_path):
    return orr.OwnerReadSpec(flag_key="store_read_reads_via_owner", error_cls=_Err, home=tmp_path,
                             never_empty="An empty answer was NOT assumed.")


def _unavailable(reason):
    return client.Unavailable(socket_path="/x/run/engramd.sock", bound=1.0, agent_steps=["a"], human_steps=["h"],
                              reason=reason)


def test_path_too_long_names_shortening_and_the_opt_out_and_not_start_the_owner(tmp_path):
    e = orr.failure(_spec(tmp_path), client, _unavailable("path_too_long"))
    text = str(e)
    assert isinstance(e, _Err)
    assert "Shorten ENGRAM_HOME" in text, text
    assert "set engramd.store_read_reads_via_owner to false" in text and "config.json" in text, text
    assert "start the owner" not in text and "start-engramd-owner" not in text, text
    assert "path_too_long" in text


def test_down_still_says_start_the_owner_and_names_the_opt_out(tmp_path):
    text = str(orr.failure(_spec(tmp_path), client, _unavailable("down")))
    assert "start the owner" in text, text
    assert "set engramd.store_read_reads_via_owner to false" in text, text
    assert "Shorten ENGRAM_HOME" not in text, text
