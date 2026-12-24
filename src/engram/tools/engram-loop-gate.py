#!/usr/bin/env python3
"""engram-loop-gate — Loop self-gate: should an autonomous wake run or re-defer?

Prints one line to stdout and exits 0 in all cases (fail-open).

A model read hold (``model-read-hold.json`` in the ENGRAM home, engram#5362) is checked first and wins
over everything, an explicit auto override included: "defer 3600", reason "model-read-hold".  That check is
not fail-open: it runs before the presence layer is even imported.

Default output:
  "defer <seconds>" when the user is currently engaged (recent activity
  within cadence.engaged_window_seconds).
  "proceed" when the loop may safely run (no recent activity, or any error).

--json: prints {"decision": ..., "defer_seconds": ..., "reason": ...}.

Part of #1456 v1 — loop-side engaged-defer self-gate.
"""

import argparse
import json
import sys
from pathlib import Path

# The siblings are stdlib-only modules. Insert the script's own
# directory so the import works whether the script is run as a CLI or
# imported from outside tools/. Matches the pattern used by forum.py.
# Appended, not inserted first: this folder holds forum.py, which would hide
# the src/forum package from every later import in the process (#4471).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
from _model_read_hold import read_hold  # noqa: E402
from _owner_read import engram_home  # noqa: E402

HOLD_DEFER_SECONDS = 3600


def _held() -> bool:
    try:
        home = engram_home()  # the same resolution the marker's writer uses
    except ValueError:
        return False  # a relative ENGRAM_HOME: no marker is written under one; the path below refuses it
    return read_hold(home) is not None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Decide whether an autonomous loop-wake should run or re-defer."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON output instead of plain text.",
    )
    args = parser.parse_args()

    try:
        if _held():
            decision, defer_seconds, reason = "defer", HOLD_DEFER_SECONDS, "model-read-hold"
        else:
            # Imported here so that nothing wrong in the presence layer can come before the hold check.
            from _status_derive import loop_gate_decision  # noqa: PLC0415
            decision, defer_seconds, reason = loop_gate_decision()
    except Exception:
        # Fail-open at the CLI layer: any unhandled exception → proceed.
        if args.json:
            print(json.dumps(
                {"decision": "proceed", "defer_seconds": 0, "reason": "cli-error"}
            ))
        else:
            print("proceed")
        sys.exit(0)

    if args.json:
        print(json.dumps(
            {"decision": decision, "defer_seconds": defer_seconds, "reason": reason}
        ))
    else:
        if decision == "defer":
            print(f"defer {defer_seconds}")
        else:
            print("proceed")

    sys.exit(0)


if __name__ == "__main__":
    main()
