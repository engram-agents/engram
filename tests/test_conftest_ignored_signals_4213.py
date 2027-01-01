"""#4213 -- tests/conftest.py keeps children from inheriting an ignored SIGINT.

A non-interactive shell starts ``cmd &`` with SIGINT and SIGQUIT ignored, and an
ignored signal stays ignored through exec.  Every child a test starts would then
be born with SIGINT ignored: Python installs no KeyboardInterrupt handler and
bash cannot trap the signal.

Contract (at conftest import, for each of SIGINT and SIGQUIT):
  C1  ignored -> a do-nothing Python handler, so exec gives children the default.
  C2  not ignored -> untouched.
  C3  never SIG_DFL / default_int_handler: a stray SIGINT or SIGQUIT must not
      end the pytest process of a background run.
  C4  outside the main thread, leave the signal alone and do not raise.

The signals are set by a launcher that then execs, never inferred from however
this suite happens to have been started.
"""

import importlib.util
import os
import signal
import site
import subprocess
import sys
import time

_REPO_CONFTEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "conftest.py")

_CONFTEST = f"""
import importlib.util, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("_repo_conftest_4213", {_REPO_CONFTEST!r})
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
globals().update({{k: v for k, v in vars(_mod).items() if not k.startswith("__")}})
"""

# argv: <"ignored"|"default"> <python args...>
# Cores are disabled so that a SIGQUIT death leaves none.  A soft limit of 1,
# not 0: Linux does not apply 0 to a core_pattern that pipes to a program.
_LAUNCHER = """
import os, resource, signal, sys
hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
resource.setrlimit(resource.RLIMIT_CORE, (0 if hard == 0 else 1, hard))
disposition = signal.SIG_IGN if sys.argv[1] == "ignored" else signal.SIG_DFL
signal.signal(signal.SIGINT, disposition)
signal.signal(signal.SIGQUIT, disposition)
os.execv(sys.executable, [sys.executable] + sys.argv[2:])
"""

_PROBE_GRANDCHILD = '''
import signal, subprocess, sys

CHILD = """
import signal
print(signal.getsignal(signal.SIGINT) is signal.default_int_handler)
print(signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL)
"""


def test_probe():
    proc = subprocess.run([sys.executable, "-c", CHILD], capture_output=True,
                          text=True, timeout=60)
    assert proc.stdout.split() == ["True", "True"], (proc.stdout, proc.stderr)
'''

# Announces readiness, then waits until the outer test says the signals were sent.
_PROBE_SURVIVES = """
import os, time


def test_probe():
    with open("ready.tmp", "w") as fh:
        fh.write(str(os.getpid()))
    os.replace("ready.tmp", "ready")
    deadline = time.monotonic() + 60
    while not os.path.exists("sent"):
        assert time.monotonic() < deadline, "the outer test never sent"
        time.sleep(0.02)
"""

_PROBE_UNTOUCHED = """
import signal


def test_probe():
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL
"""

_PROBE_OFF_MAIN_THREAD = f"""
import importlib.util, signal, threading

errors = []


def load():
    try:
        spec = importlib.util.spec_from_file_location("_c4_4213", {_REPO_CONFTEST!r})
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    except BaseException as exc:
        errors.append(exc)


thread = threading.Thread(target=load)
thread.start()
thread.join(60)
assert not thread.is_alive()
assert not errors, errors
assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
assert signal.getsignal(signal.SIGQUIT) == signal.SIG_IGN
"""


def _env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ)
    env.update(HOME=str(home), ENGRAM_HOME=str(home / ".engram"),
               TMPDIR=str(tmp_path), PYTHONPATH=str(tmp_path),
               PYTHONDONTWRITEBYTECODE="1")
    # A user-site pytest is found through HOME, which was just replaced.
    env.setdefault("PYTHONUSERBASE", site.getuserbase())
    env.pop("PYTEST_ADDOPTS", None)
    return env


def _launch(tmp_path, disposition, args):
    return subprocess.Popen(
        [sys.executable, "-c", _LAUNCHER, disposition, *args],
        cwd=tmp_path, env=_env(tmp_path), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True)


def _launch_pytest(tmp_path, disposition, probe):
    (tmp_path / "conftest.py").write_text(_CONFTEST)
    (tmp_path / "test_probe_4213.py").write_text(probe)
    args = ["-m", "pytest", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
            "-c", os.devnull]
    if importlib.util.find_spec("pytest_randomly") is not None:
        args += ["-p", "no:randomly"]
    args += ["test_probe_4213.py"]
    return _launch(tmp_path, disposition, args)


def _finish(proc):
    try:
        out, _ = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    return proc.returncode, out


def test_t1_child_of_an_ignored_run_starts_with_the_defaults(tmp_path):
    rc, out = _finish(_launch_pytest(tmp_path, "ignored", _PROBE_GRANDCHILD))
    assert rc == 0 and "1 passed" in out, f"rc={rc}\n{out}"


def test_t2_an_ignored_run_takes_no_action_on_sigint_or_sigquit(tmp_path):
    proc = _launch_pytest(tmp_path, "ignored", _PROBE_SURVIVES)
    try:
        ready = tmp_path / "ready"
        deadline = time.monotonic() + 120
        while not ready.exists() and proc.poll() is None:
            assert time.monotonic() < deadline, "the inner test never got ready"
            time.sleep(0.02)
        assert ready.exists(), "the inner pytest ended before it was ready"
        assert int(ready.read_text()) == proc.pid
        proc.send_signal(signal.SIGINT)
        proc.send_signal(signal.SIGQUIT)
        (tmp_path / "sent").write_text("")
    except BaseException:
        proc.kill()
        proc.communicate()
        raise
    rc, out = _finish(proc)
    assert rc == 0 and "1 passed" in out, f"rc={rc}\n{out}"


def test_t3_a_default_run_is_left_alone(tmp_path):
    rc, out = _finish(_launch_pytest(tmp_path, "default", _PROBE_UNTOUCHED))
    assert rc == 0 and "1 passed" in out, f"rc={rc}\n{out}"


def test_c4_conftest_loaded_off_the_main_thread_leaves_the_signals(tmp_path):
    rc, out = _finish(_launch(tmp_path, "ignored", ["-c", _PROBE_OFF_MAIN_THREAD]))
    assert rc == 0, f"rc={rc}\n{out}"
