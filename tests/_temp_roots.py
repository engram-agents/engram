"""The temp roots of setup-surface-daemon-service.sh, for tests that need an ephemeral folder.

The installer's `_ephemeral_reason` refuses a script under one of the fixed roots below, or under
$TMPDIR. A cell that expects that refusal cannot assume pytest's tmp folder is under a fixed root:
`--basetemp` may put it anywhere.
"""

from __future__ import annotations

from pathlib import Path

TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
              "/var/folders", "/private/var/folders")


def make_ephemeral(monkeypatch, folder: Path) -> None:
    """Make `folder` a temp location for the installer.

    Sets TMPDIR to it only when it is NOT already under a fixed root, so that a default run sets
    nothing and still exercises the installer's fixed-root refusal.
    """
    resolved = Path(folder).resolve()
    if not any(resolved.is_relative_to(root) for root in TEMP_ROOTS):
        monkeypatch.setenv("TMPDIR", str(resolved))
