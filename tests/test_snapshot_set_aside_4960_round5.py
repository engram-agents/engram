"""#4960 round 5: the colleague read of PR 4963.

Cells:
  r5-1  a by-hand discard that arrives before the rename finished leaves no file under the old name
  r5-1b the same when only a -wal / -shm of the old name is left
  r5-2  the probe runs at every scheduled retry once the head's failure count is K or more
"""

import json

from test_snapshot_set_aside_4960 import (  # noqa: F401  (rig is a fixture; this import also sets sys.path)
    FAIL_LOCK, K, OK, _frozen_old_pending_jobs, _set_aside_once, rig, w,
)
from test_snapshot_set_aside_4960_round3 import _undo_rename  # noqa: F401


def _request_discard(rig, turn=1, seq=1):
    (rig.pending / f"discard-{turn}-{seq}.request").write_bytes(
        json.dumps({"turn": turn, "seq": seq, "requested_at": 0}).encode())


def test_discard_before_the_rename_finishes_leaves_no_old_named_snapshot(rig):
    _set_aside_once(rig)
    _undo_rename(rig)  # entry written, snapshot still named snapshot-1-1.db
    _request_discard(rig)
    assert w._process_discard_requests() == 1
    rig.drain()
    # an older build reads the job as pending again (it ignores the new entry types), so no
    # file it could commit may be left under the old name
    assert [j for j in _frozen_old_pending_jobs(rig.entries()) if (j["turn"], j["seq"]) == (1, 1)]
    assert not (rig.pending / "snapshot-1-1.db").exists()


def test_discard_before_the_rename_finishes_removes_an_old_named_sidecar_too(rig):
    _set_aside_once(rig)
    _undo_rename(rig)
    (rig.pending / "snapshot-1-1.db").unlink()
    (rig.pending / "snapshot-1-1.db-wal").write_bytes(b"w")  # only a -wal of the old name remains
    (rig.pending / "snapshot-1-1.db-shm").write_bytes(b"s")
    _request_discard(rig)
    assert w._process_discard_requests() == 1
    rig.drain()
    assert not (rig.pending / "snapshot-1-1.db-wal").exists()
    assert not (rig.pending / "snapshot-1-1.db-shm").exists()
