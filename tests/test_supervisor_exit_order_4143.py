"""monitor-supervisor.py prints a child's last stdout line BEFORE the line that announces its exit (#4143).

The reader is held back on purpose, so the order does not depend on which thread happens to win.
A file of its own: test_monitor_supervisor.py skips itself where the umwelt plugin is not installed,
and nothing here needs that plugin.

Wrong versions these cells catch: no join in Supervisor._watcher, a join on the terminal path only,
and a join without a limit.
"""
import importlib.util
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "engram" / "tools" / "monitor-supervisor.py"


def _lines_until_exit(tmp_path, capsys, monkeypatch, name, code, hold_reader):
    """Run ONE fake child under a Supervisor whose stdout reader first calls
    `hold_reader()`; return the printed lines once the exit is announced (at most 10 s)."""
    spec = importlib.util.spec_from_file_location("monitor_supervisor_4143", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BACKOFF_BASE_SECONDS", 60)  # no restart inside the test

    class HeldReader(module.Supervisor):
        def _reader(self, child_name, pipe, out_stream, is_stdout):
            if is_stdout:
                hold_reader()
            super()._reader(child_name, pipe, out_stream, is_stdout)

    child = [sys.executable, "-c", f"print('why it stopped', flush=True); raise SystemExit({code})"]
    sup = HeldReader({name: child}, str(tmp_path / "status.json"), 60, str(tmp_path / "sup.pid"))
    printed = ""
    try:
        sup.start_child(name)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and f"[supervisor] CHILD {name} " not in printed:
            time.sleep(0.05)
            printed += capsys.readouterr().out
    finally:
        sup.shutdown.set()
    return printed.splitlines()


@pytest.mark.parametrize("name, code, announced", [
    ("updates", 2, "[supervisor] CHILD updates EXITED code=2"),
    ("bell", 1, "[supervisor] CHILD bell EXITED code=1"),
    ("bell", 2, "[supervisor] CHILD bell STOPPED code=2 (terminal; not restarting)"),
])
def test_the_last_line_of_a_child_comes_before_its_exit(tmp_path, capsys, monkeypatch, name, code, announced):
    lines = _lines_until_exit(tmp_path, capsys, monkeypatch, name, code, lambda: time.sleep(0.5))
    assert lines[:2] == [f"[{name}] why it stopped", announced], lines


def test_a_reader_that_never_ends_does_not_hide_the_exit(tmp_path, capsys, monkeypatch):
    """A grandchild that keeps the pipe open holds the reader; the exit is still announced."""
    release = threading.Event()
    try:
        lines = _lines_until_exit(tmp_path, capsys, monkeypatch, "updates", 1, release.wait)
    finally:
        release.set()
    assert lines[:1] == ["[supervisor] CHILD updates EXITED code=1"], lines
