"""#2652 (design owner's ruling on PR 5053): `_owner_read.failure()` gives an Unavailable `path_too_long` its own
remedy. No owner can listen on a path that cannot be addressed (and an owner under a shorter spelling of the
same home may be live), so "start the owner" cannot help; the text matches the snapshot and write paths of the
same file: shorten ENGRAM_HOME, or set engramd.<key> to false. Every other Unavailable keeps "start the owner"
and, like every refusal here, names the opt-out for the reader's own key.
"""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "src" / "engram" / "tools"))

import engramd_client as client  # noqa: E402
from tools import _owner_read as orr  # noqa: E402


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
