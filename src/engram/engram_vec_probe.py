#!/usr/bin/env python3
"""Can this Python use the sqlite-vec backend, and if not, why (#3142).

A Python built without loadable SQLite extensions (python.org macOS builds)
has no `sqlite3.Connection.enable_load_extension`, and semantic search then
runs on the slower pure-Python fallback. engram_core's loader and the probe
here share `load_vec`, so their classification and wording cannot disagree.

Stdlib only. Never touches knowledge.db or ENGRAM_HOME.

Run as a script: prints one line; exit 0 ok, 1 backend off, 3 unknown.
"""

import importlib
import sqlite3
import sys

STATUS_OK = "ok"
STATUS_NO_LOADER = "no_loader"
STATUS_NO_MODULE = "no_module"
STATUS_LOAD_FAILED = "load_failed"
STATUS_UNKNOWN = "unknown"

OFF_STATUSES = (STATUS_NO_LOADER, STATUS_NO_MODULE, STATUS_LOAD_FAILED)


def load_vec(conn, vec_module) -> tuple[str, str]:
    """Load sqlite-vec onto `conn`. -> (status, reason); reason is "" on ok.

    A reason names an exception type only, never its message (which can hold
    paths).
    """
    try:
        if not hasattr(conn, "enable_load_extension"):
            return STATUS_NO_LOADER, (
                "this Python's sqlite3 has no enable_load_extension "
                "(it was built without loadable SQLite extensions)"
            )
        conn.enable_load_extension(True)
        vec_module.load(conn)
        conn.enable_load_extension(False)
        return STATUS_OK, ""
    except Exception as exc:
        return STATUS_LOAD_FAILED, f"loading sqlite-vec failed ({type(exc).__name__})"


def probe_vec(connect=None, import_module=None) -> tuple[str, str]:
    """Probe on a FRESH in-memory connection. -> (status, reason). Never raises.

    `connect` and `import_module` are injectable for tests.
    """
    conn = None
    try:
        try:
            vec_module = (import_module or importlib.import_module)("sqlite_vec")
        except Exception:
            return STATUS_NO_MODULE, "the sqlite_vec module cannot be imported"
        conn = (connect or sqlite3.connect)(":memory:")
        return load_vec(conn, vec_module)
    except Exception as exc:
        return STATUS_UNKNOWN, f"probe error ({type(exc).__name__})"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def main() -> int:
    status, reason = probe_vec()
    print(f"sqlite-vec probe: {status}" + (f" ({reason})" if reason else ""))
    if status == STATUS_OK:
        return 0
    return 1 if status in OFF_STATUSES else 3


if __name__ == "__main__":
    sys.exit(main())
