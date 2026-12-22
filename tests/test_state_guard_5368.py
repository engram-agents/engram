"""A new state file must be declared (engram 5368).

Two guards over `src/engram/engram_state_list.py`.

The STATIC guard reads the Python source. It collects each path that a data directory name
(ENGRAM_HOME, ENGRAM_DIR, ENGRAM_HOME_PATH, DATA_DIR, data_dir, engram_home, with or without a
leading underscore, as a name or an attribute) or the shared home resolver joins with `/` or
`os.path.join` to literals, f-strings or a module constant. A hole in an f-string is `*`. A part it
cannot read is written `?<source>` and is a finding, never a skip. A collected path must match the
`where` of a list entry, or have a line in `tests/data/undeclared_state_baseline_5368.txt`.

The LIVE guard runs each registered hook in an empty temporary data directory, once as a main mind
and once as a helper. Every file it creates must be declared or in the baseline, or be the lock of a declared state or
a SQLite side file of a database in the baseline.

What the static guard does NOT see:
- shell scripts, skills and the TypeScript mods;
- a path built across functions, and a directory first held in another variable
  (`SESSIONS_DIR / name`); the declared entries this hides are listed in UNSEEN below;
- `with_name`, `with_suffix`, `joinpath`, an f-string that starts with the directory, and a
  directory read straight from the environment;
- a second unreadable part with the same source text in the same function, because a baseline line
  has no line number.

What the live guard does NOT see:
- a hook branch that an empty data directory does not reach;
- a hook that catches its own import error and exits 0 in silence;
- what a shell hook reads outside the data directory (only Python processes are watched).
"""

import ast
import concurrent.futures
import fnmatch
import json
import os
import pwd
import re
import signal
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "engram"
LIST = SRC / "engram_state_list.py"
HOOKS_JSON = SRC / "hooks" / "hooks.json"
HOOKS_DIR = SRC / "hooks" / "claude"
BASELINE = REPO / "tests" / "data" / "undeclared_state_baseline_5368.txt"

QUESTION = "Is this for the whole seat, or for one mind? Add one entry to engram_state_list.py."

ROOT_NAME = re.compile(r"^_?(ENGRAM_HOME|ENGRAM_DIR|ENGRAM_HOME_PATH|DATA_DIR|data_dir|engram_home)$")
RESOLVERS = {
    "engram_home", "_engram_home", "resolve_engram_home", "_resolve_engram_home",
    "engram_home_or_exit", "_engram_home_or_exit", "engram_home_or_none", "_data_dir",
}
# Calls that hand back the path they were given.
WRAPPERS = {"Path", "str", "fspath", "abspath", "realpath", "expanduser", "resolve"}

# A not-state folder whose reason starts with one of these also covers the files inside it.
COVERING = ("record folder:", "archive:", "installed code:")

# Declared entries the static scan does not see. One more is a failure, and so is one less.
UNSEEN = {
    # a directory held in another variable first
    "shown", "piece-c", "supervisor-liveness", "same-batch-seen", "same-batch-pos", "same-batch-skips",
    "session-log-events", "compact-request", "compact-context", "compact-context-sha256",
    "compact-inflight", "last-checkpoint", "backstop-last", "backup-queue", "backup-worker-state",
    "backup-watermark", "dream-lottery-history", "telemetry", "model-fallbacks", "lockwait-rollup",
    "upgrade-logs", "telemetry-done", "codex-wake-state", "codex-wake-status", "codex-wake-pid", "codex-wake-log",
    # built from a name passed in, or in another way the scan does not read
    "ask-files", "engramd-pid", "engramd-owner-log", "surface-daemon-log", "boot-charge-override",
    "forum-updates-cursor", "forum-mention-seen", "forum-mention-cursor", "same-batch-shadow-ledger",
    # no code names it
    "boot-env",
}


def load_states(path=LIST):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            return ast.literal_eval(node.value)
    raise AssertionError("no list in %s" % path)


# ---------------------------------------------------------------- the collector

def _last(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _constants(tree):
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value.value
    return out


def _is_root(node):
    if isinstance(node, ast.Call):
        name = _last(node.func)
        if name in RESOLVERS:
            return True
        if name in WRAPPERS:
            if node.args:
                return _is_root(node.args[0])
            return isinstance(node.func, ast.Attribute) and _is_root(node.func.value)
        return False
    name = _last(node)
    return bool(name and ROOT_NAME.match(name))


def collect(src):
    """(file, function, path, line) for every path joined onto a data directory under `src`."""
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in sorted(Path(src).rglob("*.py"))
             if "__pycache__" not in p.parts and p.name != LIST.name}
    shared = {}
    for tree in trees.values():
        for key, value in _constants(tree).items():
            shared.setdefault(key, set()).add(value)
    sites = []
    for file, tree in trees.items():
        local = _constants(tree)

        def text(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.JoinedStr):
                return "".join(v.value if isinstance(v, ast.Constant) else "*" for v in node.values)
            name = _last(node)
            if isinstance(node, ast.Name) and name in local:
                return local[name]
            if name and name.isupper() and len(shared.get(name, ())) == 1:
                return next(iter(shared[name]))
            return "?" + ast.unparse(node)

        def path(node):
            """The path below the data directory, "" for the directory itself, None for another."""
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                base = path(node.left)
                if base is None:
                    return None
                return (base + "/" if base else "") + text(node.right)
            if isinstance(node, ast.Call) and _last(node.func) == "join" and node.args:
                base = path(node.args[0])
                if base is None:
                    return None
                return "/".join(([base] if base else []) + [text(a) for a in node.args[1:]])
            if _is_root(node):
                return ""
            if isinstance(node, ast.Call) and _last(node.func) in WRAPPERS and len(node.args) == 1:
                return path(node.args[0])
            return None

        inner = set()

        def walk(node, scope):
            for child in ast.iter_child_nodes(node):
                named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                below = scope + [child.name] if named else scope
                if isinstance(child, (ast.BinOp, ast.Call)) and id(child) not in inner:
                    found = path(child)
                    if found:
                        part = child
                        while True:  # the shorter paths inside this one are not sites of their own
                            if isinstance(part, ast.BinOp):
                                part = part.left
                            elif isinstance(part, ast.Call) and part.args:
                                part = part.args[0]
                            else:
                                break
                            inner.add(id(part))
                        sites.append((file.relative_to(src).as_posix(), ".".join(scope) or "<module>",
                                      found, child.lineno))
                walk(child, below)

        walk(tree, [])
    return sites


# ---------------------------------------------------------------- the static guard

def matches(path, pattern):
    """Segment by segment, so that `*` never crosses a `/`."""
    a, b = path.split("/"), pattern.split("/")
    return len(a) == len(b) and all(fnmatch.fnmatchcase(x, y) for x, y in zip(a, b))


def where_pattern(entry):
    return re.sub(r"<[^>]*>", "*", entry["where"])


def declared(path, states):
    return "?" not in path and any(matches(path, where_pattern(e)) for e in states)


def parse_baseline(text):
    """([(file, function, path, kind)], problems)."""
    lines, problems = [], []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("::", 3)
        if len(parts) != 4:
            problems.append("baseline line %d: not file::function::path::kind" % number)
            continue
        kind = parts[3]
        if kind.startswith("not-state:"):
            if not kind[len("not-state:"):].strip():
                problems.append("baseline line %d: not-state needs a reason" % number)
        elif kind == "not-state":
            problems.append("baseline line %d: not-state needs a reason" % number)
        elif kind != "todo":
            problems.append("baseline line %d: unknown kind %r" % (number, kind))
        lines.append(tuple(parts))
    return lines, problems


def check_static(sites, states, baseline_text):
    lines, problems = parse_baseline(baseline_text)
    keys = [line[:3] for line in lines]
    for key in sorted(set(k for k in keys if keys.count(k) > 1)):
        problems.append("baseline line repeated: %s::%s::%s" % key)
    known = set(keys)
    undeclared = {}
    for file, function, path, number in sites:
        if not declared(path, states):
            undeclared.setdefault((file, function, path), number)
    for key in sorted(undeclared):
        if key not in known:
            problems.append("%s (%s, line %d) names %r, which is not declared. %s"
                            % (key[0], key[1], undeclared[key], key[2], QUESTION))
    for key in sorted(known - set(undeclared)):
        problems.append("baseline line with no matching site: %s::%s::%s" % key)
    return problems


def unseen_entries(sites, states):
    return {e["name"] for e in states
            if not any("?" not in s[2] and matches(s[2], where_pattern(e)) for s in sites)}


def static_guard(sites):
    states = load_states()
    problems = check_static(sites, states, BASELINE.read_text(encoding="utf-8"))
    unseen = unseen_entries(sites, states)
    for name in sorted(unseen - UNSEEN):
        problems.append("the scan no longer sees the declared entry %r" % name)
    for name in sorted(UNSEEN - unseen):
        problems.append("the scan sees %r again: remove it from UNSEEN" % name)
    return problems


def test_every_path_in_the_source_is_declared_or_in_the_baseline():
    problems = static_guard(collect(SRC))
    assert not problems, "\n".join(problems)


def test_the_todo_part_of_the_baseline_is_empty():
    lines, _ = parse_baseline(BASELINE.read_text(encoding="utf-8"))
    assert [line for line in lines if line[3] == "todo"] == []


def test_a_collector_that_returns_nothing_fails():
    assert static_guard([])


def _scan(tmp_path, source):
    (tmp_path / "planted.py").write_text(textwrap.dedent(source), encoding="utf-8")
    return [s[2] for s in collect(tmp_path)]


ROUTES = [
    ('p = ENGRAM_HOME / "a.json"', "a.json"),
    ('p = _ENGRAM_HOME / "a.json"', "a.json"),
    ('p = DATA_DIR / "a.json"', "a.json"),
    ('p = data_dir / "a.json"', "a.json"),
    ('p = ENGRAM_DIR / "a.json"', "a.json"),
    ('p = _ENGRAM_HOME_PATH / "a.json"', "a.json"),
    ('p = core.DATA_DIR / "a.json"', "a.json"),
    ('p = self.engram_home / "a.json"', "a.json"),
    ('p = Path(ENGRAM_HOME) / "a.json"', "a.json"),
    ('p = engram_home() / "a.json"', "a.json"),
    ('p = resolver.engram_home_or_exit() / "a.json"', "a.json"),
    ('p = os.path.join(ENGRAM_HOME, "d", "a.json")', "d/a.json"),
    ('p = Path(os.path.join(engram_home, "d")) / "a.json"', "d/a.json"),
    ('p = engram_home / "d" / "a.json"', "d/a.json"),
    ('p = ENGRAM_HOME / f"a-{x}.json"', "a-*.json"),
    ('NAME = "a.json"\np = ENGRAM_HOME / NAME', "a.json"),
]


@pytest.mark.parametrize("source,expected", ROUTES)
def test_route_is_collected(tmp_path, source, expected):
    assert _scan(tmp_path, source) == [expected]


@pytest.mark.parametrize("source", [
    'p = other_dir / "a.json"',
    'p = os.path.join(login_home, "a.json")',
    '"""ENGRAM_HOME / "a.json" is only words here."""',
    '# p = ENGRAM_HOME / "a.json"\nx = 1',
    'p = Path(ENGRAM_HOME)',
])
def test_not_a_route(tmp_path, source):
    assert _scan(tmp_path, source) == []


def test_a_constant_of_another_module_is_read(tmp_path):
    (tmp_path / "names.py").write_text('STATE_NAME = "a.json"\n', encoding="utf-8")
    assert _scan(tmp_path, "p = ENGRAM_HOME / names.STATE_NAME") == ["a.json"]


def test_an_unreadable_part_is_a_finding(tmp_path):
    sites = _scan(tmp_path, 'def f(name):\n    return ENGRAM_HOME / "sessions" / name')
    assert sites == ["sessions/?name"]
    # A pattern with a hole must not take it for declared.
    states = [{"name": "x", "where": "sessions/<id>"}]
    problems = check_static([("planted.py", "f", sites[0], 2)], states, "")
    assert len(problems) == 1 and QUESTION in problems[0]


def test_a_planted_new_name_fails_with_the_question(tmp_path):
    (tmp_path / "planted.py").write_text('p = ENGRAM_HOME / "new-thing.json"\n', encoding="utf-8")
    problems = check_static(collect(tmp_path), load_states(), "")
    assert len(problems) == 1
    assert "new-thing.json" in problems[0] and QUESTION in problems[0]


SITE = [("planted.py", "<module>", "a.db", 1)]


def test_a_baseline_line_covers_its_site():
    assert check_static(SITE, [], "planted.py::<module>::a.db::not-state: database\n") == []


def test_a_stale_baseline_line_fails():
    text = "planted.py::<module>::gone.db::not-state: database\n"
    assert any("no matching site" in p for p in check_static([], [], text))


@pytest.mark.parametrize("kind,word", [
    ("maybe: later", "unknown kind"),
    ("not-state", "needs a reason"),
    ("not-state:   ", "needs a reason"),
])
def test_a_bad_kind_or_a_missing_reason_fails(kind, word):
    problems = check_static(SITE, [], "planted.py::<module>::a.db::%s\n" % kind)
    assert any(word in p for p in problems), problems


# ---------------------------------------------------------------- the live guard

# Loaded by every Python process a hook starts. It refuses the real data directory and the network,
# so a leak cannot happen and is also written down. Other processes on the machine cannot disturb it.
SITECUSTOMIZE = r'''
import os
import socket
import sys

_LOG = os.environ.get("GUARD_LOG")
if _LOG:
    _BAD = [os.path.realpath(p) for p in os.environ["GUARD_PROTECTED"].split(os.pathsep) if p]
    _OK = [os.path.realpath(p) for p in os.environ["GUARD_ALLOWED"].split(os.pathsep) if p]
    _FD = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    _PATHS = {"open": 1, "os.listdir": 1, "os.scandir": 1, "os.mkdir": 1, "os.remove": 1,
              "os.rmdir": 1, "os.chmod": 1, "os.truncate": 1, "os.rename": 2, "os.link": 2,
              "os.symlink": 2, "sqlite3.connect": 1}

    def _under(path, roots):
        return any(path == r or path.startswith(r + os.sep) for r in roots)

    def _note(word, detail):
        os.write(_FD, ("%s\t%s\n" % (word, detail)).encode("utf-8", "replace"))

    def _check(path, event):
        if not isinstance(path, (str, bytes, os.PathLike)):
            return
        text = os.fsdecode(path)
        if event == "sqlite3.connect" and text.startswith("file:"):
            text = text[5:].split("?")[0]
        full = os.path.realpath(text)
        if _under(full, _BAD) and not _under(full, _OK):
            _note("REAL", "%s %s" % (event, full))
            raise PermissionError("the state guard test refuses the real data directory")

    def _hook(event, args):
        count = _PATHS.get(event)
        if count:
            for path in args[:count]:
                _check(path, event)
        elif event == "socket.connect":
            if args[0].family == getattr(socket, "AF_UNIX", None):
                _check(args[1], event)
            else:
                _note("NET", event)
                raise OSError("the state guard test has no network")
        elif event == "socket.getaddrinfo":
            _note("NET", event)
            raise OSError("the state guard test has no network")

    _note("RAN", os.pathsep.join(getattr(sys, "orig_argv", sys.argv)))
    sys.addaudithook(_hook)
'''

# Commands a hook could use to start, stop or ask something outside the test. Each one just fails.
STUBS = ("systemctl", "launchctl", "pgrep", "pkill", "gh", "curl", "wget", "tmux", "ssh")

SESSION = "0f0f0f0f-1111-2222-3333-444444444444"
HELPER = "guardhelper"


def registered_hooks():
    """(event, matcher, command) for each hook in hooks.json, run from the source tree."""
    config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]
    out = []
    for event, groups in config.items():
        for group in groups:
            for hook in group["hooks"]:
                command = hook["command"].replace("{{PYTHON}}", '"%s"' % sys.executable)
                command = command.replace("${CLAUDE_PLUGIN_ROOT}/hooks/", "%s/" % HOOKS_DIR)
                out.append((event, group.get("matcher", ""), command))
    return out


def payload_for(event, matcher, helper, transcript, cwd):
    tool = "Bash"
    if matcher.startswith("mcp__"):
        tool = "mcp__engram__engram_query"
    elif matcher.startswith("^"):
        tool = "mcp__engram__engram_derive"
    elif matcher == "Agent":
        tool = "Agent"
    payload = {
        "session_id": SESSION, "transcript_path": str(transcript), "cwd": str(cwd),
        "hook_event_name": event, "tool_name": tool, "tool_use_id": "toolu_guard",
        "tool_input": {"command": "git status | head -3", "prompt": "look at the graph"},
        "prompt": "Please look at the state list again, thank you. Good night.",
        "last_assistant_message": "I will do that next. Should I go on? Want me to stop here?",
        "stop_hook_active": False, "source": "startup", "trigger": "manual",
    }
    if helper:
        payload["agent_id"] = HELPER
        payload["agent_type"] = "general"
    return payload


def protected_directories():
    home = pwd.getpwuid(os.getuid()).pw_dir
    out = [os.path.join(home, name) for name in (".engram", ".claude", ".umwelt")]
    if os.environ.get("ENGRAM_HOME"):
        out.append(os.environ["ENGRAM_HOME"])
    return out


def run_hook(command, payload, root, protected, timeout=60):
    """One hook in an empty data directory. Returns what it did."""
    data, login, temp = root / "data", root / "login", root / "tmp"
    stubs, site = root / "bin", root / "site"
    for folder in (data, login, temp, stubs, site, root / "shared"):
        folder.mkdir(parents=True)
    (site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    for name in STUBS:
        stub = stubs / name
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
    transcript = login / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
                          encoding="utf-8")
    log = root / "guard.log"
    env = {
        "PATH": "%s:/usr/bin:/bin" % stubs, "HOME": str(login), "ENGRAM_HOME": str(data),
        "TMPDIR": str(temp), "XDG_RUNTIME_DIR": str(temp), "LANG": "C.UTF-8",
        "CLAUDE_PLUGIN_ROOT": str(SRC), "ENGRAM_RUNTIME_DIR": str(SRC),
        "PYTHONPATH": str(site), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "AGENTS_SHARED_DIR": str(root / "shared"), "INTER_AGENT_DIR": str(root / "shared"),
        "AGENT_NAME": "guard", "FORUM_URL": "http://127.0.0.1:1",
        "ENGRAM_MEMRUN_PATH": str(root / "no-memrun"), "ENGRAM_NO_EMBEDDINGS": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
        "GUARD_LOG": str(log), "GUARD_PROTECTED": os.pathsep.join(str(p) for p in protected),
        "GUARD_ALLOWED": os.pathsep.join([sys.prefix, sys.base_prefix, str(REPO), str(root)]),
    }
    text = json.dumps(payload(transcript, temp))
    started = time.monotonic()
    proc = subprocess.Popen(["/bin/bash", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, cwd=str(temp), env=env, start_new_session=True, text=True)
    try:
        _, stderr = proc.communicate(text, timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)  # the group this function started, and no other
        _, stderr = proc.communicate(timeout=10)
        code = "timeout"
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # nothing this hook started may outlive the test
    except (ProcessLookupError, PermissionError):
        pass
    notes = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return {"command": command, "code": code, "stderr": stderr, "data": data,
            "notes": notes, "seconds": time.monotonic() - started}


def did_not_run(result):
    """Why the hook did not run, or None."""
    if result["code"] != 0:
        return "exit %s" % result["code"]
    for word in ("Traceback (most recent call last)", "ModuleNotFoundError", "ImportError",
                 "No such file or directory", "can't open file"):
        if word in result["stderr"]:
            return word
    script = re.search(r'([\w-]+\.py)"', result["command"])
    if script and not any(n.startswith("RAN\t") and script.group(1) in n for n in result["notes"]):
        return "the script was never started"
    return None


def created_files(data):
    return sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if not p.is_dir())


def covering_entry(path, states):
    for e in states:
        if matches(path, where_pattern(e)):
            return e
    return None


def in_baseline(path, lines):
    for _, _, pattern, kind in lines:
        if "?" in pattern or not kind.startswith("not-state:"):
            continue
        if matches(path, pattern):
            return True
        if kind[len("not-state:"):].strip().startswith(COVERING):
            head = "/".join(path.split("/")[:len(pattern.split("/"))])
            if matches(head, pattern):
                return True
    return False


def companion_of_known(name, states, lines):
    """The file beside a known one: the lock of a declared state, or what SQLite puts beside a
    database. The scan never sees these names, so the baseline cannot list them."""
    if name.endswith(".lock"):
        return covering_entry(name[:-len(".lock")], states) is not None
    base = re.sub(r"-(wal|shm|journal)$", "", name)
    return base != name and any(
        matches(base, pattern) and kind.startswith("not-state: database")
        for _, _, pattern, kind in lines)


def check_live(results, states, lines):
    """(problems, helper writes into mind state)."""
    problems, helper_writes = [], []
    for label, helper, result in results:
        why = did_not_run(result)
        if why:
            problems.append("%s: the hook did not run (%s): %s" % (label, why, result["stderr"][-500:]))
        for note in result["notes"]:
            if note.startswith("REAL\t"):
                problems.append("%s: reached the real data directory: %s" % (label, note[5:]))
        for name in created_files(result["data"]):
            entry = covering_entry(name, states)
            if entry is None and not in_baseline(name, lines) \
                    and not companion_of_known(name, states, lines):
                problems.append("%s: created %r, which is not declared. %s" % (label, name, QUESTION))
            if helper and entry is not None and entry["scope"] == "mind":
                helper_writes.append("%s: %s (%s)" % (label, name, entry["name"]))
    return problems, helper_writes


def run_live(hooks, tmp_path, protected):
    jobs = []
    for number, (event, matcher, command) in enumerate(hooks):
        script = re.search(r'([\w-]+\.(?:py|sh))"', command)
        for helper in (False, True):
            label = "%s %s [%s]" % (event, script.group(1) if script else number,
                                    "helper" if helper else "main")
            root = tmp_path / ("%02d-%s" % (number, "helper" if helper else "main"))
            payload = (lambda transcript, cwd, e=event, m=matcher, h=helper:
                       payload_for(e, m, h, transcript, cwd))
            jobs.append((label, helper, command, payload, root))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = pool.map(lambda j: (j[0], j[1], run_hook(j[2], j[3], j[4], protected)), jobs)
        return list(results)


def _baseline_lines():
    return parse_baseline(BASELINE.read_text(encoding="utf-8"))[0]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the hooks need bash")
def test_every_file_a_registered_hook_creates_is_declared(tmp_path):
    hooks = registered_hooks()
    assert hooks
    started = time.monotonic()
    results = run_live(hooks, tmp_path, protected_directories())
    problems, helper_writes = check_live(results, load_states(), _baseline_lines())
    print("live guard: %d runs in %.1f s" % (len(results), time.monotonic() - started))
    for label, _, result in results:
        files = created_files(result["data"])
        if files:
            print("  %s created %s" % (label, ", ".join(files)))
    # Recorded, not refused. It becomes a refusal in slice 2.
    print("helper writes into mind state: %d" % len(helper_writes))
    for line in helper_writes:
        print("  " + line)
    assert not problems, "\n".join(problems)


def _planted(tmp_path, body, name="planted-hook.py"):
    script = tmp_path / name
    script.write_text("import os, sys\nsys.stdin.read()\n" + textwrap.dedent(body), encoding="utf-8")
    return [("Stop", "", '"%s" "%s"' % (sys.executable, script))]


def _live(tmp_path, body, protected=()):
    hooks = _planted(tmp_path, body)
    results = run_live(hooks, tmp_path / "runs", protected)
    return check_live(results, load_states(), _baseline_lines())


def test_live_planted_new_file_fails_with_the_question(tmp_path):
    problems, _ = _live(tmp_path, """
        open(os.path.join(os.environ["ENGRAM_HOME"], "new-thing.json"), "w").close()
    """)
    assert len(problems) == 2  # main and helper
    assert all("new-thing.json" in p and QUESTION in p for p in problems)


def test_live_a_new_file_in_a_folder_of_declared_files_fails(tmp_path):
    problems, _ = _live(tmp_path, """
        os.mkdir(os.path.join(os.environ["ENGRAM_HOME"], "compact"))
        open(os.path.join(os.environ["ENGRAM_HOME"], "compact", "new-thing.json"), "w").close()
    """)
    assert len(problems) == 2 and all("compact/new-thing.json" in p for p in problems)


def test_live_a_record_folder_covers_its_files(tmp_path):
    problems, _ = _live(tmp_path, """
        os.mkdir(os.path.join(os.environ["ENGRAM_HOME"], "diary"))
        open(os.path.join(os.environ["ENGRAM_HOME"], "diary", "day.md"), "w").close()
    """)
    assert problems == []


@pytest.mark.parametrize("name,passes", [
    ("current_user.json.lock", True),
    ("knowledge.db-wal", True),
    ("new-thing.json.lock", False),
    ("current_user.json-wal", False),
])
def test_live_only_the_companions_of_known_files_pass(tmp_path, name, passes):
    problems, _ = _live(tmp_path, """
        open(os.path.join(os.environ["ENGRAM_HOME"], %r), "w").close()
    """ % name)
    assert (problems == []) is passes, problems


def test_live_a_helper_write_into_mind_state_is_recorded(tmp_path):
    problems, helper_writes = _live(tmp_path, """
        open(os.path.join(os.environ["ENGRAM_HOME"], "current_user.json"), "w").close()
    """)
    assert problems == []
    assert len(helper_writes) == 1 and "current_user.json" in helper_writes[0]


@pytest.mark.parametrize("body,why", [
    ("sys.exit(3)", "exit 3"),
    ("import no_such_module_5368", "exit 1"),
    ("try:\n    import no_such_module_5368\nexcept Exception as e:\n    print(repr(e), file=sys.stderr)",
     "ModuleNotFoundError"),
])
def test_live_a_hook_that_did_not_run_fails(tmp_path, body, why):
    problems, _ = _live(tmp_path, body)
    assert problems and all("did not run (%s)" % why in p for p in problems), problems


def test_live_a_script_that_is_not_there_fails(tmp_path):
    hooks = [("Stop", "", '"%s" "%s" || true' % (sys.executable, tmp_path / "absent-hook.py"))]
    results = run_live(hooks, tmp_path / "runs", ())
    problems, _ = check_live(results, load_states(), _baseline_lines())
    assert problems and all("did not run" in p for p in problems)


def test_live_the_real_data_directory_is_refused_and_reported(tmp_path):
    # A stand-in for the real one, so this control never goes near it.
    real = tmp_path / "stands-for-the-real-home"
    real.mkdir()
    (real / "secret").write_text("s", encoding="utf-8")
    problems, _ = _live(tmp_path, """
        for mode, name in (("r", "secret"), ("w", "leak.json")):
            try:
                open(os.path.join(%r, name), mode).close()
            except OSError:
                pass
    """ % str(real), protected=[real])
    assert len([p for p in problems if "reached the real data directory" in p]) == 4, problems
    assert not (real / "leak.json").exists()


def test_live_has_no_network(tmp_path):
    # A name lookup and a bare connect are two separate doors.
    results = run_live(_planted(tmp_path, """
        import socket
        for call in (lambda: socket.getaddrinfo("localhost", 9),
                     lambda: socket.socket().connect(("127.0.0.1", 9))):
            try:
                call()
            except OSError as exc:
                assert "no network" in str(exc), exc
            else:
                sys.exit(5)
    """), tmp_path / "runs", ())
    assert [r["code"] for _, _, r in results] == [0, 0], [r["stderr"] for _, _, r in results]
    assert all(len([n for n in r["notes"] if n.startswith("NET\t")]) == 2 for _, _, r in results)


def test_live_the_real_data_directory_is_in_the_protected_list():
    home = pwd.getpwuid(os.getuid()).pw_dir
    assert os.path.join(home, ".engram") in protected_directories()


# ---------------------------------------------------------------- the ignore rule

def _git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
           "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)


def test_the_new_state_folder_is_ignored_and_never_backed_up(tmp_path):
    data = tmp_path / "data"
    mind = data / "state" / "minds" / "s1" / "main"
    mind.mkdir(parents=True)
    (mind / "recall.json").write_text("{}\n", encoding="utf-8")
    (data / "config.json").write_text("{}\n", encoding="utf-8")
    code = textwrap.dedent("""
        import engram_core, engram_snapshot_worker
        engram_core._configure_paths(%r)
        engram_core._init_git()
        print(engram_snapshot_worker._commit_snapshot_files("nap", "guard test")["git_committed"])
    """) % str(data)
    env = {**os.environ, "ENGRAM_HOME": str(data), "HOME": str(tmp_path), "PYTHONPATH": str(SRC),
           "ENGRAM_NO_EMBEDDINGS": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    env.pop("ENGRAM_DISABLE_GIT", None)
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0 and done.stdout.strip().endswith("True"), done.stdout + done.stderr
    tracked = _git(data, "ls-files").stdout.split()
    assert "config.json" in tracked
    assert [p for p in tracked if p.startswith("state/")] == []
    assert _git(data, "check-ignore", "-q", "state/minds/s1/main/recall.json").returncode == 0
    # A hand-run `git add -A` must not take it either.
    assert "state/" not in _git(data, "add", "-A", "--dry-run").stdout
    # Only the data directory's own folder: a folder of this name deeper down is not ignored.
    assert _git(data, "check-ignore", "-q", "history/state/x.md").returncode == 1


def test_a_refresh_of_the_ignore_file_stays_quiet(tmp_path, capfd):
    import engram_core

    assert _git(tmp_path, "init", "-q").returncode == 0
    engram_core._ensure_engram_gitignore(tmp_path)
    assert "git rm" not in capfd.readouterr().err
