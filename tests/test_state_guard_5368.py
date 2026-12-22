"""A new state file must be declared (engram 5368).

Two guards over `src/engram/engram_state_list.py`.

The STATIC guard reads the Python files under `src/engram`, except the list. It collects a path below
the data directory that is made with `/`, `os.path.join`, `.joinpath(...)` or `Path(directory, part)`.
It takes these for the data directory:
- a name or attribute ENGRAM_HOME, ENGRAM_DIR, ENGRAM_HOME_PATH, DATA_DIR, data_dir or engram_home,
  with or without a leading underscore; a call of the shared home resolver;
- `os.environ["ENGRAM_HOME"]`, `os.environ.get("ENGRAM_HOME", ...)`, `os.getenv("ENGRAM_HOME", ...)`;
- any of these inside `Path`, `str`, `os.fspath`, `abspath`, `realpath`, `expanduser` or `.resolve()`.

A directory can come through a name given by `name = value` or `name: type = value`: in the function,
a function around it, the class body or the module (under `global` it counts for the module), also in
several steps. The nearest of these that binds the name wins. Each value gives a site, and so does
each side of `a or b` and of `x if c else y`. Inside its own value a name means only a value assigned
above it. A name spelled like the data directory is taken for it when no value of it is below the data
directory, and also when it is a parameter. An attribute spelled like it is taken for the data
directory itself, whatever was assigned to it.

A part of the path is read from a literal, an f-string (a hole is `*`), a name holding one of these,
or a constant in capitals to which the modules that
define it give one value (only plain `NAME = "text"` lines count as a definition). A part it can
read in no way is written `?<source>` and is a finding, also beside a readable value of the same name.
A value from an argument, a loop or unpacking is not: then only the readable value is seen.

A collected path must fit the `where` of a list entry, or have a line in
`tests/data/undeclared_state_baseline_5368.txt`: one `*::*::<path>` line for a path the scan can
read, a line for one file and function for a path with a `?`.

The static guard promises nothing beyond those forms. Among what it does NOT see:
- shell scripts, skills and the TypeScript mods;
- `with_name`, `with_suffix`, string addition, `%`, `.format`, an f-string that starts with the
  directory, `.parent`, and a subscript other than the environment (`cfg["data_dir"]`);
- a directory under a name of its own: passed in as a parameter (`home`), returned by a function,
  held in an attribute (`self.dir`) or imported from another module; an environment held in a name;
- a name given by unpacking, a loop, `with`, `:=`, `/=` or under `nonlocal`;
- the value a caller passes for a file name that also has a literal value (`if not n: n = "a.json"`);
- a second unreadable part with the same source text in the same function, because a baseline line
  has no line number;
- a new name that fits the pattern of a declared entry: `sessions/new.json` is taken for
  `sessions/<session id>.json`.
The declared entries that no collected path fits are listed in UNSEEN below.

The LIVE guard runs each hook registered in `hooks.json` in an empty temporary data directory, once
as a main mind and once as a helper. Each file left in that directory must fit a list entry or a
`*::*` line of the baseline, lie in a baseline folder whose reason says record folder, archive or
installed code, or be the lock of a declared state or a SQLite side file of a database in the
baseline.

What the live guard does NOT see:
- a file written outside the data directory, such as into the temporary login home or temporary
  folder. In a Python process that a hook starts, a call in `_PATHS` below that reaches a real data
  directory is refused, and that is reported. Not watched: a shell, a Python started with `-S`, `-I`
  or `-E` or with an environment of its own, a path under the interpreter's own folder, and a link
  in the data directory that points out of it;
- a file that is created and removed in one run, and an empty folder;
- a new name that fits the pattern of a declared entry, or a new file inside a record folder;
- a hook branch that an empty data directory does not reach;
- a hook that catches its own import error and exits 0 in silence;
- what a shell hook reads or writes in a real data directory (only Python processes are watched).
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

# In the live run, a not-state folder whose reason starts with one of these also covers its files.
COVERING = ("record folder:", "archive:", "installed code:")

# Declared entries that no collected path fits. One more is a failure, and so is one less.
UNSEEN = {
    # the directory comes in as a parameter under another name
    "engramd-owner-log", "engramd-pid", "model-fallbacks", "same-batch-shadow-ledger",
    "supervisor-liveness", "upgrade-logs", "backup-watermark",
    "codex-wake-state", "codex-wake-status", "codex-wake-pid", "codex-wake-log",
    # a function returns the directory
    "backup-worker-state", "telemetry", "telemetry-done", "same-batch-seen", "same-batch-pos",
    "same-batch-skips",
    # an attribute holds the directory
    "lockwait-rollup", "session-log-events",
    # the file name comes from a loop over names
    "compact-inflight", "boot-charge-override",
    # the name is made with with_name
    "dream-lottery-history",
    # under src/engram, only shell scripts build these names
    "surface-daemon-log", "forum-updates-cursor", "forum-mention-seen", "forum-mention-cursor",
    # no code under src/engram builds the name
    "boot-env", "ask-files",
}


def load_states(path=LIST):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            return ast.literal_eval(node.value)
    raise AssertionError("no list in %s" % path)


# ---------------------------------------------------------------- the collector

COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef) + COMPREHENSIONS
END = (float("inf"), 0)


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


class _Scope:
    """The names one module, function, class body or comprehension binds, and no inner one."""

    def __init__(self, node):
        self.node, self.values, self.params = node, {}, set()
        self.globals, self.inner, assigned = set(), [], []
        todo = list(ast.iter_child_nodes(node))
        while todo:
            child = todo.pop()
            if isinstance(child, SCOPES):
                self.inner.append(child)
                name = getattr(child, "name", None)
            else:
                todo.extend(ast.iter_child_nodes(child))
                name = None
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    name = child.id
                elif isinstance(child, ast.arg):
                    name = child.arg
                    self.params.add(name)
                elif isinstance(child, ast.alias):
                    name = child.asname or child.name.split(".")[0]
                elif isinstance(child, ast.ExceptHandler):
                    name = child.name
                elif isinstance(child, ast.Global):
                    self.globals.update(child.names)
                elif isinstance(child, ast.Assign):
                    assigned += [(t.id, child.value) for t in child.targets if isinstance(t, ast.Name)]
                elif isinstance(child, ast.AnnAssign) and child.value and isinstance(child.target, ast.Name):
                    assigned.append((child.target.id, child.value))
            if name:
                self.values.setdefault(name, [])
        self.assigned = sorted(assigned, key=lambda a: (a[1].lineno, a[1].col_offset))


def _chains(tree):
    """(id(scope node) -> the scopes whose names it sees, the module first;
    id(value of a name) -> the `used` that holds inside that value)."""
    chains, scopes, own = {}, [], {}

    def build(node, outer):
        scope = _Scope(node)
        chain = [s for s in outer if not isinstance(s.node, ast.ClassDef)] + [scope]
        chains[id(node)] = chain
        scopes.append(chain)
        for child in scope.inner:
            build(child, chain)

    build(tree, [])
    module = scopes[0][-1]
    for chain in scopes:
        scope = chain[-1]
        for name in scope.globals:
            scope.values.pop(name, None)
            module.values.setdefault(name, [])
        for name, value in scope.assigned:
            home = module if name in scope.globals else scope
            home.values[name].append((value, chain))
            own[id(value)] = {(id(home), name): (value.lineno, value.col_offset)}
    return chains, own


def _environment(node):
    """os.environ["ENGRAM_HOME"], environ.get("ENGRAM_HOME", ...), os.getenv("ENGRAM_HOME", ...)."""
    if isinstance(node, ast.Subscript):
        owner, key = node.value, node.slice
    elif isinstance(node, ast.Call) and node.args and (
            _last(node.func) == "getenv" or (_last(node.func) == "get" and isinstance(node.func, ast.Attribute)
                                             and _last(node.func.value) == "environ")):
        owner, key = None, node.args[0]
    else:
        return False
    return (owner is None or _last(owner) == "environ") \
        and isinstance(key, ast.Constant) and key.value == "ENGRAM_HOME"


def _split(node):
    """(the expressions this one takes its directory from, the parts it adds to them)."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [node.left], [node.right]
    if isinstance(node, ast.IfExp):
        return [node.body, node.orelse], []
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return node.values, []
    if isinstance(node, ast.Call):
        name = _last(node.func)
        method = [node.func.value] if isinstance(node.func, ast.Attribute) else []
        if name == "join" and node.args:
            return node.args[:1], node.args[1:]
        if name == "joinpath":
            return method, node.args
        if name == "Path" and node.args:
            return node.args[:1], node.args[1:]
        if name in WRAPPERS:
            return node.args[:1] or method, []
    return [], []


class _Reader:
    """Follows the names of one file. `used` maps a name on the way to the place of its value:
    inside that value the same name means only an earlier value, so no chain of names goes round."""

    def __init__(self, shared):
        self.shared = shared

    def values(self, name, chain, used):
        """(the scope that binds `name` or None, [(value, its chain, the new `used`)])."""
        for index in range(len(chain) - 1, -1, -1):
            scope = chain[index]
            if name in scope.values:
                key = (id(scope), name)
                return scope, [(value, where, {**used, key: (value.lineno, value.col_offset)})
                               for value, where in scope.values[name]
                               if (value.lineno, value.col_offset) < used.get(key, END)]
        return None, []

    def paths(self, node, chain, used):
        """The paths below the data directory that `node` can be; "" is the directory itself."""
        if isinstance(node, ast.Name):
            scope, values = self.values(node.id, chain, used)
            out = set()
            for value, where, below in values:
                out |= self.paths(value, where, below)
            if ROOT_NAME.match(node.id) and (not out or node.id in scope.params):
                out.add("")
            return out
        if isinstance(node, ast.Attribute):
            return {""} if ROOT_NAME.match(node.attr) else set()
        if _environment(node) or (isinstance(node, ast.Call) and _last(node.func) in RESOLVERS):
            return {""}
        bases, parts = _split(node)
        out = set()
        for base in bases:
            out |= self.paths(base, chain, used)
        for part in parts:
            if not out:
                break
            out = {(head + "/" if head else "") + tail
                   for head in out for tail in self.texts(part, chain, used)}
        return out

    def texts(self, node, chain, used):
        """The strings a part can be; `?<source>` for what cannot be read."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.JoinedStr):
            return {"".join(v.value if isinstance(v, ast.Constant) else "*" for v in node.values)}
        name = _last(node)
        if isinstance(node, ast.Name):
            scope, values = self.values(name, chain, used)
            out = set()
            for value, where, below in values:
                out |= {"?" + name if text.startswith("?") else text
                        for text in self.texts(value, where, below)}
            if out or (scope and (scope.values[name] or name in scope.params)):
                return out or {"?" + name}
        if name and name.isupper() and len(self.shared.get(name, ())) == 1:
            return set(self.shared[name])
        return {"?" + ast.unparse(node)}


def collect(src):
    """(file, function, path, line) for every path joined onto a data directory under `src`."""
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in sorted(Path(src).rglob("*.py"))
             if "__pycache__" not in p.parts and p.name != LIST.name}
    shared = {}
    for tree in trees.values():
        for key, value in _constants(tree).items():
            shared.setdefault(key, set()).add(value)
    reader = _Reader(shared)
    sites = []
    for file, tree in trees.items():
        (chains, own), inner = _chains(tree), set()

        def walk(node, chain, names, used):
            for child in ast.iter_child_nodes(node):
                here = {**used, **own.get(id(child), {})}
                if isinstance(child, (ast.BinOp, ast.Call)) and id(child) not in inner:
                    found = sorted(reader.paths(child, chain, here) - {""})
                    if found:
                        todo = list(_split(child)[0])
                        while todo:  # the shorter paths inside this one are not sites of their own
                            part = todo.pop()
                            inner.add(id(part))
                            todo.extend(_split(part)[0])
                        sites.extend((file.relative_to(src).as_posix(), ".".join(names) or "<module>",
                                      path, child.lineno) for path in found)
                named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                walk(child, chains.get(id(child), chain), names + [child.name] if named else names, here)

        walk(tree, chains[id(tree)], [], {})
    return sites


# ---------------------------------------------------------------- the static guard

def matches(path, pattern):
    """Segment by segment, so that `*` never crosses a `/`."""
    a, b = path.split("/"), pattern.split("/")
    return len(a) == len(b) and all(fnmatch.fnmatchcase(x, y) for x, y in zip(a, b))


def where_pattern(entry):
    return re.sub(r"<[^>]*>", "*", entry["where"])


def fits(path, entry):
    """`path` is a file of `entry`. A `<...>` of the entry never stands for a dot, so that
    `sessions/<session id>.json` does not take `sessions/<id>.new.json` for its own."""
    pattern = where_pattern(entry)
    return matches(path, pattern) and \
        [part.count(".") for part in path.split("/")] == [part.count(".") for part in pattern.split("/")]


def declared(path, states):
    return "?" not in path and any(fits(path, e) for e in states)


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
    """A readable path has one baseline line, `*::*::<path>`, for every file and function. A path
    with an unreadable part keeps its file and function."""
    lines, problems = parse_baseline(baseline_text)
    keys = [line[:3] for line in lines]
    for key in sorted(set(k for k in keys if keys.count(k) > 1)):
        problems.append("baseline line repeated: %s::%s::%s" % key)
    known = set(keys)
    everywhere = {path for file, function, path in known if (file, function) == ("*", "*")}
    for file, function, path in sorted(known):
        key = (file, function, path)
        if "?" in path:
            if "*" in (file, function):
                problems.append("an unreadable path keeps its file and function: %s::%s::%s" % key)
        elif (file, function) != ("*", "*"):
            problems.append("a readable path is listed once, as *::*, not %s::%s::%s" % key)
            if path in everywhere:
                problems.append("both a *::* line and a per-function line for %r" % path)
    undeclared = {}
    for file, function, path, number in sites:
        if not declared(path, states):
            key = ("*", "*", path) if "?" not in path else (file, function, path)
            undeclared.setdefault(key, (file, function, number))
    for key in sorted(undeclared):
        if key not in known:
            file, function, number = undeclared[key]
            problems.append("%s (%s, line %d) names %r, which is not declared. %s"
                            % (file, function, number, key[2], QUESTION))
    for key in sorted(known - set(undeclared)):
        if key[:2] == ("*", "*") or "?" in key[2]:
            problems.append("baseline line with no matching site: %s::%s::%s" % key)
    return problems


def unseen_entries(sites, states):
    return {e["name"] for e in states
            if not any("?" not in s[2] and fits(s[2], e) for s in sites)}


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
UNREADABLE = [("planted.py", "f", "?n", 1)]


def test_a_baseline_line_covers_its_site():
    assert check_static(SITE, [], "*::*::a.db::not-state: database\n") == []
    assert check_static(UNREADABLE, [], "planted.py::f::?n::not-state: a loop\n") == []


def test_a_line_for_a_path_covers_every_file_and_function():
    sites = SITE + [("other.py", "f", "a.db", 7)]
    assert check_static(sites, [], "*::*::a.db::not-state: database\n") == []


@pytest.mark.parametrize("text", [
    "*::*::gone.db::not-state: database\n",
    "planted.py::f::?gone::not-state: a loop\n",
])
def test_a_stale_baseline_line_fails(text):
    assert any("no matching site" in p for p in check_static([], [], text))


@pytest.mark.parametrize("text", [
    "*::*::?n::not-state: a loop\n",
    "planted.py::*::?n::not-state: a loop\n",
    "*::f::?n::not-state: a loop\n",
])
def test_a_star_for_an_unreadable_path_is_refused(text):
    problems = check_static(UNREADABLE, [], text)
    assert any("keeps its file and function" in p for p in problems), problems


@pytest.mark.parametrize("line", ["planted.py::<module>", "planted.py::*", "*::<module>"])
def test_a_readable_path_is_listed_for_every_file_or_not_at_all(line):
    problems = check_static(SITE, [], "%s::a.db::not-state: database\n" % line)
    assert any("is listed once, as *::*" in p for p in problems), problems


def test_both_kinds_of_line_for_one_path_fail():
    text = "*::*::a.db::not-state: database\nplanted.py::<module>::a.db::not-state: database\n"
    assert any("both a *::* line and a per-function line" in p for p in check_static(SITE, [], text))


@pytest.mark.parametrize("kind,word", [
    ("maybe: later", "unknown kind"),
    ("not-state", "needs a reason"),
    ("not-state:   ", "needs a reason"),
])
def test_a_bad_kind_or_a_missing_reason_fails(kind, word):
    problems = check_static(SITE, [], "*::*::a.db::%s\n" % kind)
    assert any(word in p for p in problems), problems


# ---------------------------------------------------------------- names, branches and several parts

FOLDER_LINE = "*::*::sessions::not-state: folder: its files are declared\n"
NEW = "new-thing.txt"

# {sub} is empty, or a directory that already has a baseline line.
SEEN_FORMS = {
    "a module name": 'S = ENGRAM_HOME{sub}\np = S / "new-thing.txt"',
    "a function name": 'def f():\n    d = ENGRAM_HOME{sub}\n    return d / "new-thing.txt"',
    "a class body name": 'class C:\n    d = ENGRAM_HOME{sub}\n    p = d / "new-thing.txt"',
    "an annotated name": 'S: Path = ENGRAM_HOME{sub}\np = S / "new-thing.txt"',
    "a closure": 'def f():\n    d = ENGRAM_HOME{sub}\n    def g():\n        return d / "new-thing.txt"',
    "a global": 'def s():\n    global S\n    S = ENGRAM_HOME{sub}\ndef f():\n    return S / "new-thing.txt"',
    "two steps": 'A = ENGRAM_HOME{sub}\nB = A\np = B / "new-thing.txt"',
    "a name for the file": 'def f():\n    n = "new-thing.txt"\n    return ENGRAM_HOME{sub} / n',
    "the first of two values": 'def f(x):\n    d = ENGRAM_HOME{sub}\n    if x:\n        d = ENGRAM_HOME / "other"\n'
                               '    return d / "new-thing.txt"',
    "the second of two values": 'def f(x):\n    d = ENGRAM_HOME / "other"\n    if x:\n        d = ENGRAM_HOME{sub}\n'
                                '    return d / "new-thing.txt"',
    "a resolved path": 'p = (ENGRAM_HOME{sub}).resolve() / "new-thing.txt"',
    "or, first": 'p = ((ENGRAM_HOME{sub}) or elsewhere) / "new-thing.txt"',
    "or, last": 'p = (elsewhere or ENGRAM_HOME{sub}) / "new-thing.txt"',
    "if, first": 'p = ((ENGRAM_HOME{sub}) if x else elsewhere) / "new-thing.txt"',
    "if, last": 'p = (elsewhere if x else ENGRAM_HOME{sub}) / "new-thing.txt"',
    "joinpath": 'p = (ENGRAM_HOME{sub}).joinpath("new-thing.txt")',
    "Path of several parts": 'p = Path(ENGRAM_HOME{sub}, "new-thing.txt")',
    "environ, subscript": 'p = Path(os.environ["ENGRAM_HOME"]){sub} / "new-thing.txt"',
    "environ, get": 'p = Path(os.environ.get("ENGRAM_HOME", d)){sub} / "new-thing.txt"',
    "getenv": 'p = Path(os.getenv("ENGRAM_HOME")){sub} / "new-thing.txt"',
}


def _problems(tmp_path, source, baseline="", states=None):
    (tmp_path / "planted.py").write_text(textwrap.dedent(source) + "\n", encoding="utf-8")
    return check_static(collect(tmp_path), load_states() if states is None else states, baseline)


@pytest.mark.parametrize("form", sorted(SEEN_FORMS))
def test_a_new_name_alone_is_reported(tmp_path, form):
    problems = _problems(tmp_path, SEEN_FORMS[form].format(sub=""))
    assert any("names %r," % NEW in p and QUESTION in p for p in problems), problems


@pytest.mark.parametrize("form", sorted(SEEN_FORMS))
def test_a_new_name_under_a_known_directory_is_reported(tmp_path, form):
    source = 'KNOWN = ENGRAM_HOME / "sessions"\n' + SEEN_FORMS[form].format(sub=' / "sessions"')
    problems = _problems(tmp_path, source, FOLDER_LINE)
    assert any("names %r," % ("sessions/" + NEW) in p and QUESTION in p for p in problems), problems


def test_a_new_session_file_through_a_directory_name_is_reported(tmp_path):
    source = 'S = ENGRAM_HOME / "sessions"\np = S / f"{sid}.new.json"'
    problems = _problems(tmp_path, source, FOLDER_LINE)
    assert len(problems) == 1 and "names 'sessions/*.new.json'," in problems[0], problems


def test_a_declared_session_file_through_a_directory_name_passes(tmp_path):
    source = 'S = ENGRAM_HOME / "sessions"\np = S / f"{sid}.json"'
    assert _problems(tmp_path, source, FOLDER_LINE) == []


def test_a_placeholder_does_not_stand_for_a_dot():
    states = load_states()
    assert covering_entry("sessions/abc.json", states)["name"] == "session-marker"
    assert covering_entry("sessions/abc.new.json", states) is None


@pytest.mark.parametrize("source,expected", [
    ('def f(x):\n    d = ENGRAM_HOME / "a"\n    if x:\n        d = ENGRAM_HOME / "b"\n    p = d / "n"',
     ["a", "a/n", "b", "b/n"]),
    ('p = ((ENGRAM_HOME / "a") if x else (ENGRAM_HOME / "b")) / "n"', ["a/n", "b/n"]),
    ('p = ((ENGRAM_HOME / "a") or (ENGRAM_HOME / "b")) / "n"', ["a/n", "b/n"]),
    ('p = ENGRAM_HOME.joinpath("a", "n")', ["a/n"]),
    ('p = Path(ENGRAM_HOME, "a", "n")', ["a/n"]),
    ('def f(x):\n    n = "a"\n    if x:\n        n = f"b-{x}"\n    p = ENGRAM_HOME / n', ["a", "b-*"]),
    ('def f(x):\n    n = "a"\n    if x:\n        n = x\n    p = ENGRAM_HOME / n', ["?n", "a"]),
    ('def f(data_dir):\n    if not data_dir:\n        data_dir = ENGRAM_HOME / "a"\n    p = data_dir / "n"',
     ["a", "a/n", "n"]),
])
def test_every_value_and_every_branch_gives_a_site(tmp_path, source, expected):
    assert sorted(_scan(tmp_path, source)) == expected


@pytest.mark.parametrize("source,expected", [
    ('d = ENGRAM_HOME\nd = d / "a"\np = d / "n"', ["a", "a/n", "n"]),
    ('a = b / "x"\nb = a / "y"\np = a / "n"', []),
    ('def f():\n    data_dir = Path(data_dir)\n    p = data_dir / "n"', ["n"]),
    ('def f():\n    n = n\n    p = ENGRAM_HOME / n', ["?n"]),
])
def test_a_name_that_refers_to_itself_ends(tmp_path, source, expected):
    assert sorted(_scan(tmp_path, source)) == expected


def test_an_unreadable_value_beside_a_readable_one_is_a_finding(tmp_path):
    source = 'n = "a.json"\nif x:\n    n = make_name()\np = ENGRAM_HOME / n'
    assert sorted(_scan(tmp_path, source)) == ["?n", "a.json"]


@pytest.mark.parametrize("function", [
    'def f():\n    d = other\n    return d / "n"',
    'def f(d):\n    return d / "n"',
    'def f():\n    for d in other:\n        p = d / "n"',
    'def f():\n    return [d / "n" for d in other]',
    'def f():\n    from other import d\n    return d / "n"',
])
def test_a_function_name_hides_a_module_name(tmp_path, function):
    assert _scan(tmp_path, 'd = ENGRAM_HOME / "a"\n' + function) == ["a"]


def test_a_comprehension_name_does_not_hide_the_name_outside_it(tmp_path):
    source = 'd = ENGRAM_HOME / "a"\ndef f():\n    x = [d for d in other]\n    return d / "n"'
    assert _scan(tmp_path, source) == ["a", "a/n"]


@pytest.mark.parametrize("source,expected", [
    ('def f(data_dir):\n    data_dir = ENGRAM_HOME / "a"\n    p = data_dir / "n"', ["a", "a/n", "n"]),
    ('self.data_dir = ENGRAM_HOME / "a"\np = self.data_dir / "n"', ["a", "n"]),
    ('p = (ENGRAM_HOME.expanduser().resolve(strict=True)) / "n"', ["n"]),
])
def test_what_a_name_spelled_like_the_data_directory_is_taken_for(tmp_path, source, expected):
    assert sorted(_scan(tmp_path, source)) == expected


def test_a_class_body_name_is_not_seen_by_a_method(tmp_path):
    source = 'class C:\n    d = ENGRAM_HOME / "a"\n    def f(self):\n        return d / "n"'
    assert _scan(tmp_path, source) == ["a"]


# One for each form the docstring names as not seen. Each source writes new-thing.txt in real Python.
NOT_SEEN = {
    "with_name": 'p = (ENGRAM_HOME / "a").with_name("new-thing.txt")',
    "with_suffix": 'p = (ENGRAM_HOME / "new-thing").with_suffix(".txt")',
    "string addition": 'p = str(ENGRAM_HOME) + "/new-thing.txt"',
    "percent": 'p = "%s/new-thing.txt" % ENGRAM_HOME',
    "format": 'p = "{}/new-thing.txt".format(ENGRAM_HOME)',
    "f-string": 'p = f"{ENGRAM_HOME}/new-thing.txt"',
    "subscript": 'p = cfg["data_dir"] / "new-thing.txt"',
    "parent": 'p = (ENGRAM_HOME / "a.db").parent / "new-thing.txt"',
    "environment held elsewhere": 'e = os.environ\np = Path(e["ENGRAM_HOME"]) / "new-thing.txt"',
    "parameter": 'def f(d):\n    return d / "new-thing.txt"\nf(ENGRAM_HOME)',
    "returned by a function": 'def d():\n    return ENGRAM_HOME / "a"\np = d() / "new-thing.txt"',
    "attribute": 'class C:\n    def f(self):\n        self.d = ENGRAM_HOME / "a"\n'
                 '        return self.d / "new-thing.txt"',
    "unpacking": 'd, e = ENGRAM_HOME / "a", 1\np = d / "new-thing.txt"',
    "loop": 'for d in (ENGRAM_HOME / "a",):\n    p = d / "new-thing.txt"',
    "with": 'with scope(ENGRAM_HOME / "a") as d:\n    p = d / "new-thing.txt"',
    "walrus": 'if (d := ENGRAM_HOME / "a"):\n    p = d / "new-thing.txt"',
    "augmented": 'd = ENGRAM_HOME\nd /= "new-thing.txt"',
    "nonlocal": 'def f():\n    d = None\n    def g():\n        nonlocal d\n        d = ENGRAM_HOME\n    g()\n'
                '    return d / "new-thing.txt"',
    "a value beside a literal": 'def f(n):\n    if not n:\n        n = "a.json"\n    return ENGRAM_HOME / n\n'
                                'f("new-thing.txt")',
    "a parameter called home": 'def f(home):\n    return home / "new-thing.txt"',
}


@pytest.mark.parametrize("form", sorted(NOT_SEEN))
def test_a_form_the_docstring_calls_unseen_is_unseen(tmp_path, form):
    assert not [path for path in _scan(tmp_path, NOT_SEEN[form]) if path.endswith("new-thing.txt")]


def test_a_path_imported_from_another_module_is_not_seen(tmp_path):
    (tmp_path / "names.py").write_text('STATE_DIR = ENGRAM_HOME / "a"\n', encoding="utf-8")
    for source in ('from names import STATE_DIR\np = STATE_DIR / "new-thing.txt"',
                   'import names\np = names.STATE_DIR / "new-thing.txt"'):
        assert _scan(tmp_path, source) == ["a"]


def test_a_folder_line_does_not_cover_a_new_file_in_the_static_guard(tmp_path):
    problems = _problems(tmp_path, 'p = ENGRAM_HOME / "diary" / "new-thing.txt"',
                         "*::*::diary::not-state: record folder: diary entries\n")
    assert any("names 'diary/new-thing.txt'," in p for p in problems), problems


def test_only_python_files_are_read(tmp_path):
    for name in ("hook.sh", "SKILL.md", "mod.ts"):
        (tmp_path / name).write_text('ENGRAM_HOME / "new-thing.txt"\n', encoding="utf-8")
    assert collect(tmp_path) == []


def test_a_second_unreadable_part_of_the_same_text_is_not_reported(tmp_path):
    source = 'def f(n):\n    open(ENGRAM_HOME / n)\n    n = other\n    open(ENGRAM_HOME / n)'
    assert _problems(tmp_path, source, "planted.py::f::?n::not-state: a loop\n") == []


def test_a_new_name_that_fits_a_declared_pattern_is_taken_for_it(tmp_path):
    assert _problems(tmp_path, 'p = ENGRAM_HOME / "sessions" / "new.json"') == []


# ---------------------------------------------------------------- the live guard

# Loaded by each Python process a hook starts, unless it was started with `-S`, `-I` or `-E`. For the calls
# it watches it refuses the real data directory and the network, and writes the attempt down. Other
# processes on the machine cannot disturb it.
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
              "os.rmdir": 1, "os.chmod": 1, "os.chown": 1, "os.utime": 1, "os.truncate": 1,
              "os.rename": 2, "os.link": 2, "os.symlink": 2, "sqlite3.connect": 1}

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
        os.killpg(proc.pid, signal.SIGKILL)  # what is left of its group; a child in a session of its own is not reached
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
        if fits(path, e):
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


@pytest.mark.parametrize("body", [
    'open(os.path.join(os.environ["HOME"], "new-thing.json"), "w").close()',
    'open(os.path.join(os.environ["TMPDIR"], "new-thing.json"), "w").close()',
    'p = os.path.join(os.environ["ENGRAM_HOME"], "new-thing.json")\nopen(p, "w").close()\nos.remove(p)',
    'os.mkdir(os.path.join(os.environ["ENGRAM_HOME"], "new-thing"))',
    'os.mkdir(os.path.join(os.environ["ENGRAM_HOME"], "sessions"))\n'
    'open(os.path.join(os.environ["ENGRAM_HOME"], "sessions", "new.json"), "w").close()',
    'try:\n    import no_such_module_5368\nexcept ImportError:\n    pass',
])
def test_live_what_the_docstring_says_it_does_not_see(tmp_path, body):
    problems, _ = _live(tmp_path, body)
    assert problems == []


def test_live_what_a_shell_hook_does_in_a_protected_directory_is_not_seen(tmp_path):
    real = tmp_path / "stands-for-the-real-home"
    real.mkdir()
    (real / "secret").write_text("s", encoding="utf-8")
    command = 'cat "%s"; : > "%s"' % (real / "secret", real / "leak.json")
    results = run_live([("Stop", "", command)], tmp_path / "runs", [real])
    problems, _ = check_live(results, load_states(), _baseline_lines())
    assert problems == [] and (real / "leak.json").exists()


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


def test_live_a_changed_time_or_owner_in_the_real_directory_is_refused(tmp_path):
    real = tmp_path / "stands-for-the-real-home"
    real.mkdir()
    (real / "secret").write_text("s", encoding="utf-8")
    os.utime(real / "secret", (1, 1))
    problems, _ = _live(tmp_path, """
        name = os.path.join(%r, "secret")
        for call in (lambda: os.utime(name, (5, 5)), lambda: os.chown(name, -1, -1)):
            try:
                call()
            except OSError:
                pass
    """ % str(real), protected=[real])
    assert len([p for p in problems if "reached the real data directory" in p]) == 4, problems
    assert (real / "secret").stat().st_mtime == 1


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
