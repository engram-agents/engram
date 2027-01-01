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

A directory or a path can also come through a function of the same file:
- a parameter takes each argument given for it at a call in this file, by position or by keyword,
  and its default value. A method called on an object does not count `self` or `cls`. After a
  starred argument no position is known;
- a call of the function is what its `return` values are, with the arguments of that call.
A bare `f(...)` means every function called `f` outside a class body, `x.f(...)` every method called
`f`, whatever `x` is. A parameter used as a part of the path is also `?<parameter>` unless a call that
surely means the function gives it a value. That is a bare `f(...)`, or `x.f(...)` where `x` is:
- a class of the file, called or not, and `f` is a method of it or of a class above it;
- `self` or `cls`, and `f` is a method of the class around the call, or of one above or below it;
- `super()`, and `f` is a method of a class above the one around the call.
A class is above another when the file says so by the names of the bases. Another `x` may be no
object of this file. A default value does not count. A parameter that a caller only hands on stays
unknown when it is unknown in the caller. A value made from the parameter itself, such as
`self.get(name + ".bak")` inside `get`, does not count, also not through other names or methods.
Inside a function each parameter takes the arguments of every call, so two parameters give every
combination. Functions that call themselves or each other are followed a bounded number of times. A
path that would still take too long to read fails with its line.

A part of the path, the name joined on, is read from a literal, an f-string (a hole is `*`), a name
holding one of these, or a constant in capitals to which the modules that define it give one value.
In `a + b`, `a % b` and `a.format(b)` an operand that cannot be read is `*` when literal text stands
beside it; a format string that cannot be read leaves the whole part unreadable. An operand fills
only a `%` conversion `s` without a key, or a `{}` or numbered field without a format; every other
field is `*`. A starred tuple or list after the directory, `*NAMES`, gives its elements.
Only plain `NAME = "text"` lines, and tuples of such text, count as a definition of a constant. A part
that can be read in no way is written `?<source>` and is a finding. That also
holds beside a readable value of the same name, except for a value from a loop or unpacking: then only
the readable value is seen.

A collected path must fit the `where` of a list entry, or have a line in
`tests/data/undeclared_state_baseline_5368.txt`: one `*::*::<path>` line for a path the scan can
read, a line for one file and function for a path with a `?`.

The static guard promises nothing beyond those forms. Among what it does NOT see:
- shell scripts, skills and the TypeScript mods;
- a directory made another way: `Path.home() / ".engram"`, `os.path.dirname(...)`;
- `with_name`, `with_suffix`, `.parent`, and a subscript other than the environment
  (`cfg["data_dir"]`);
- a directory put together with `+`, `%`, `.format` or an f-string that starts with the directory;
  these are read in the name joined on, not in the directory;
- under a name of its own, a directory that crosses a file boundary: imported from another module,
  returned by a function of another module, or passed in by a call in another file. A parameter that
  is given a value in this file is read from those values alone, and no `?` stands for what other
  files pass;
- what a function yields, what `await` gives, the arguments of a constructor (`C(x)` does not reach
  `__init__`), of a lambda, or of a function handed over or called under another name (`run(f, x)`,
  `g = f`), and the items of a starred argument (`f(*x)`, `f(**x)`). Such a call leaves no finding
  when another call gives the parameter a readable value;
- `C.f(obj, x)`, a method called on its class with the object as an argument: the positions shift;
- a starred argument that holds the directory itself (`os.path.join(*parts)`);
- a file name returned by a function: the part is `?`, a finding that does not name the file;
- a parameter's unknown name (`cfg.get("a")`, where `cfg` may be anything), once a sure call in the
  file gives the parameter a value. A method that another class overrides counts there too;
- a directory held in an attribute (`self.dir`, also a property), an environment held in a name,
  and `a and b`;
- a name given by unpacking, a loop, `with`, `:=`, `/=` or under `nonlocal`;
- a value from a loop or unpacking, for a file name that also has a readable one;
- a second unreadable part with the same source text in the same function, because a baseline line
  has no line number;
- a new name that fits the pattern of a declared entry: `sessions/new.json` is taken for
  `sessions/<session id>.json`.
It can also name a path that nobody writes: a function that saves both here and somewhere else gives
every combination of its directories and names.
The declared entries that no collected path fits are listed in UNSEEN below.

The LIVE guard runs each hook registered in `hooks.json` in an empty temporary data directory, once
as a main mind and once as a helper. Each file left in that directory must fit a list entry or a
`*::*` line of the baseline, lie in a baseline folder whose reason says record folder, archive or
installed code, or be the lock of a declared state or a SQLite side file of a database in the
baseline. An entry whose `where` is `state/` fits only its own file in the folders the state module
makes: `state/seat/`, or `main/` and `helper-<agent id>/` below `state/minds/<session id>/`.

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
import contextlib
import fnmatch
import json
import os
import pwd
import re
import signal
import shutil
import string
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
    # under state/: only the state module builds the path, from the entry's name
    "transcript-path",
    "cleanup-seen",
    "seat-stamp",
    "in-turn-recall",
    "shown",
    "deference-detected",
    # the directory comes in as a parameter and no call in the same file says what it is
    "engramd-owner-log", "engramd-pid",
    # an attribute holds the directory: of the object, or of the parsed command line
    "backup-watermark", "codex-wake-state", "codex-wake-status", "codex-wake-pid", "codex-wake-log",
    "lockwait-rollup", "session-log-events",
    # the file name comes from a loop over names
    "compact-inflight", "boot-charge-override",
    # the name is made with with_name, or by adding to the whole path
    "dream-lottery-history", "telemetry-done", "health-dream-projection-error",
    # a part of the path cannot be read, so its site has a baseline line instead
    "recall-route-ledger",
    # under src/engram, only shell scripts build these names
    "surface-daemon-log", "forum-updates-cursor", "forum-mention-seen", "forum-mention-cursor",
    # no code under src/engram builds the name
    "boot-env", "ask-files",
    "loop-scratch", "upgrade-pre-sha", "repo-aliases", "dream-person-known-findings", "forum-url-answer",
    "forum-url-hint", "viz-agents", "viz-server-output", "ci-cost-record", "codex-loop-host-state",
    "boot-cwd", "wake-checker-heartbeat", "credential-probe-result", "selfreload-rows",
    "selfreload-last-replace", "health-repair-record", "autostart-launch-log", "telegram-state",
    "finalize-name-record",
    # only the text of a prompt names it
    "sleep-lock",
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
# One conversion of a `%` format string: the mapping key and the type letter.
PERCENT = re.compile(r"%(\([^)]*\))?[-#0 +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?([diouxXeEfFgGcrsa%])")
# How often one parameter is followed on one way: into its argument, and once more when that argument
# leads back to it.
DEPTH = 2
# How many expressions may be read, and strings made, for one site. The work can double with each function in a chain,
# so a guard without a limit could hang. The real source needed 2023 at most when this was written.
MAX_STEPS = 200000


class TooManySteps(Exception):
    pass


def _last(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _constants(tree):
    """(name -> string, name -> tuple of strings) among the module's own assignments."""
    out, rows = {}, {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        try:
            value = ast.literal_eval(node.value)
        except ValueError:
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if isinstance(value, str):
                out[target.id] = value
            elif isinstance(value, (tuple, list)) and all(isinstance(v, str) for v in value):
                rows[target.id] = tuple(value)
    return out, rows


class _Scope:
    """The names one module, function, class body or comprehension binds, and no inner one."""

    def __init__(self, node):
        self.node, self.values, self.params = node, {}, set()
        self.owner = None  # the name of the class whose body this is in, however deep
        self.sure = set()  # parameters that a call which surely means this function gives a value
        self.globals, self.inner, assigned = set(), [], []
        self.calls, self.returns = [], []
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
                elif isinstance(child, ast.Call):
                    self.calls.append(child)
                elif isinstance(child, ast.Return) and child.value:
                    self.returns.append(child.value)
                elif isinstance(child, ast.Assign):
                    assigned += [(t.id, child.value) for t in child.targets if isinstance(t, ast.Name)]
                elif isinstance(child, ast.AnnAssign) and child.value and isinstance(child.target, ast.Name):
                    assigned.append((child.target.id, child.value))
            if name:
                self.values.setdefault(name, [])
        self.assigned = sorted(assigned, key=lambda a: (a[1].lineno, a[1].col_offset))


def _defaults(args):
    """parameter name -> its default value."""
    positional = args.posonlyargs + args.args
    out = {a.arg: value for a, value in zip(positional[::-1], args.defaults[::-1])}
    out.update({a.arg: value for a, value in zip(args.kwonlyargs, args.kw_defaults) if value})
    return out


def _given(args, call):
    """parameter name -> the argument this call gives it. After a starred argument no position is
    known. A method called on an object does not count `self` or `cls`."""
    positional = [a.arg for a in args.posonlyargs + args.args]
    if isinstance(call.func, ast.Attribute) and positional[:1] in (["self"], ["cls"]):
        positional = positional[1:]
    out = {}
    for name, value in zip(positional, call.args):
        if isinstance(value, ast.Starred):
            break
        out[name] = value
    named = {a.arg for a in args.args + args.kwonlyargs}
    out.update({k.arg: k.value for k in call.keywords if k.arg in named})
    return out


def _targets(functions, call):
    """The functions of this file that `call` can mean: a bare name means every function of that
    name outside a class body, a call on an object every method of that name."""
    kind = isinstance(call.func, ast.Attribute)
    return functions.get((kind, _last(call.func)), ())


def _above(name, bases):
    """The class `name` and every class of the file above it. `bases`: class name -> names of its bases."""
    out, todo = set(), [name]
    while todo:
        name = todo.pop()
        if name in bases and name not in out:
            out.add(name)
            todo.extend(bases[name])
    return out


def _sure(call, here, there, bases):
    """Does `call`, made in the class `here`, surely mean a function of this file, when the function it
    may mean is in the class `there`? `x.f(...)` can be a method of anything, so it does only when `x` is
    a class of the file, called or not, and `there` is that class or above it. For `self` and `cls` the
    class is `here`, and `there` may be below it too; for `super()` it is above `here`."""
    if not isinstance(call.func, ast.Attribute):
        return True
    owner = call.func.value
    if isinstance(owner, ast.Call):
        owner = owner.func
    if not isinstance(owner, ast.Name):
        return False
    if owner.id in ("self", "cls"):
        return there in _above(here, bases) or here in _above(there, bases)
    if owner.id == "super":
        return there != here and there in _above(here, bases)
    return there in _above(owner.id, bases)


def _parameters(value, chain):
    """(scope, name) of each parameter that `value` is built from, also through names assigned on the way."""
    out, seen, todo = set(), set(), [(value, chain)]
    while todo:
        value, chain = todo.pop()
        for node in ast.walk(value):
            if not isinstance(node, ast.Name):
                continue
            home = next((s for s in chain[::-1] if node.id in s.values), None)
            if home is None or (home, node.id) in seen:
                continue
            seen.add((home, node.id))
            if node.id in home.params:
                out.add((home, node.id))
            todo.extend((v, where) for v, where, argument in home.values[node.id] if not argument)
    return out


def _chains(tree):
    """(id(scope node) -> the scopes whose names it sees, the module first;
    id(value of a name) -> the `used` that holds inside that value;
    (is a method, name) -> the chain of each function of the file)."""
    chains, scopes, own, functions = {}, [], {}, {}

    def build(node, outer, method, owner):
        scope = _Scope(node)
        scope.owner = owner = node.name if isinstance(node, ast.ClassDef) else owner
        chain = [s for s in outer if not isinstance(s.node, ast.ClassDef)] + [scope]
        chains[id(node)] = chain
        scopes.append(chain)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault((method, node.name), []).append(chain)
        for child in scope.inner:
            build(child, chain, isinstance(node, ast.ClassDef), owner)

    build(tree, [], False, None)
    module = scopes[0][-1]
    for chain in scopes:
        scope = chain[-1]
        for name in scope.globals:
            scope.values.pop(name, None)
            module.values.setdefault(name, [])
        for name, value in scope.assigned:
            home = module if name in scope.globals else scope
            home.values[name].append((value, chain, False))
            own[id(value)] = {(id(home), name): (value.lineno, value.col_offset)}

    def passed(function, name, value, chain):
        if name in function.values:
            function.values[name].append((value, chain, True))
            own[id(value)] = {**own.get(id(value), {}), ("arg", id(value)): True}

    bases = {}
    for chain in scopes:
        if isinstance(chain[-1].node, ast.ClassDef):
            bases.setdefault(chain[-1].node.name, set()).update(map(_last, chain[-1].node.bases))
    built = {}  # a parameter -> for each value a sure call gives it, the parameters this value is built from
    for chain in scopes:
        if isinstance(chain[-1].node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for name, value in _defaults(chain[-1].node.args).items():
                passed(chain[-1], name, value, chain[:-1])
        for call in chain[-1].calls:
            for target in _targets(functions, call):
                sure = _sure(call, chain[-1].owner, target[-1].owner, bases)
                for name, value in _given(target[-1].node.args, call).items():
                    passed(target[-1], name, value, chain)
                    if sure:
                        built.setdefault((target[-1], name), []).append(_parameters(value, chain))
    links = {parameter: set().union(*found) for parameter, found in built.items()}

    def leads_to(sources, parameter):
        seen, todo = set(), list(sources)
        while todo:
            source = todo.pop()
            if source not in seen:
                seen.add(source)
                todo.extend(links.get(source, ()))
        return parameter in seen

    for parameter, found in built.items():
        # a value made from the parameter itself, perhaps around a circle, proves nothing
        if not all(leads_to(sources, parameter) for sources in found):
            parameter[0].sure.add(parameter[1])
    return chains, own, functions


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
    """Follows the names, calls and parameters of one file.

    `used` marks what is on the way to here, so that no chain goes round: a name to the place of its
    value (inside that value the same name means only an earlier one), an argument, how often a
    parameter was followed, and a function whose return is being read.
    `env` holds the parameters of the calls being read: (id(scope), name) -> the argument with the
    scopes, `used` and `env` of its caller. A parameter not in it takes the arguments of every call."""

    def __init__(self, shared, rows):
        self.shared, self.shared_rows, self.functions = shared, rows, {}
        self.steps = 0  # taken for the present site

    def step(self, count=1):
        self.steps += count
        if self.steps > MAX_STEPS:
            raise TooManySteps

    def values(self, name, chain, used, env):
        """(the scope that binds `name` or None, [(value, its chain, the new `used`, its `env`)])."""
        for index in range(len(chain) - 1, -1, -1):
            scope = chain[index]
            if name not in scope.values:
                continue
            key = (id(scope), name)
            bound = env.get(key)
            out = []
            for value, where, argument in scope.values[name]:
                if not argument:
                    place = (value.lineno, value.col_offset)
                    if place < used.get(key, END):
                        out.append((value, where, {**used, key: place}, env))
                elif not bound:
                    depth = used.get(("depth",) + key, 0)
                    if ("arg", id(value)) not in used and depth < DEPTH:
                        below = {**used, ("arg", id(value)): True, ("depth",) + key: depth + 1}
                        out.append((value, where, below, {}))
            return scope, out + [bound] if bound else out
        return None, []

    def returned(self, call, chain, used, env):
        """(value, chain, used, env) for each return of each function `call` can mean."""
        for function in _targets(self.functions, call):
            scope = function[-1]
            marker = ("return", id(scope))
            if marker in used or not scope.returns:
                continue
            frame = {key: value for key, value in env.items() if key[0] != id(scope)}
            for name, value in _defaults(scope.node.args).items():
                frame[id(scope), name] = (value, function[:-1], used, {})
            for name, value in _given(scope.node.args, call).items():
                frame[id(scope), name] = (value, chain, used, env)
            for value in scope.returns:
                yield value, function, {**used, marker: True}, frame

    def paths(self, node, chain, used, env):
        """The paths below the data directory that `node` can be; "" is the directory itself."""
        self.step()
        if isinstance(node, ast.Name):
            scope, values = self.values(node.id, chain, used, env)
            out = set()
            for value, where, below, frame in values:
                out |= self.paths(value, where, below, frame)
            if ROOT_NAME.match(node.id) and (not out or node.id in scope.params):
                out.add("")
            return out
        if isinstance(node, ast.Attribute):
            return {""} if ROOT_NAME.match(node.attr) else set()
        if _environment(node) or (isinstance(node, ast.Call) and _last(node.func) in RESOLVERS):
            return {""}
        returns = set()  # added to the reading below, never instead of it: a method can be called `join`
        if isinstance(node, ast.Call):
            for value, where, below, frame in self.returned(node, chain, used, env):
                returns |= self.paths(value, where, below, frame)
        bases, parts = _split(node)
        out = set()
        for base in bases:
            out |= self.paths(base, chain, used, env)
        for part in parts:
            if not out:
                break
            if isinstance(part, ast.Starred):
                rows = self.rows(part.value, chain, used, env)
            else:
                rows = [[self.texts(part, chain, used, env)]]
            longer = set()
            for row in rows:
                heads = out
                for tails in row:
                    self.step(len(heads) * len(tails))
                    heads = {(head + "/" if head else "") + tail for head in heads for tail in tails}
                longer |= heads
            out = longer
        return out | returns

    @staticmethod
    def unsure(name, scope, env):
        """Is `name` a parameter that no call read here, and none that surely means this function, gives a value?"""
        return name in scope.params and name not in scope.sure and (id(scope), name) not in env

    def rows(self, node, chain, used, env):
        """What `*node` can give: for each value of `node`, the strings of each of its elements."""
        self.step()
        if isinstance(node, (ast.Tuple, ast.List)):
            return [[self.texts(element, chain, used, env) for element in node.elts]]
        name = _last(node)
        if isinstance(node, ast.Name):
            scope, values = self.values(name, chain, used, env)
            out = []
            for value, where, below, frame in values:
                out += self.rows(value, where, below, frame)
            if out or (scope and (scope.values[name] or name in scope.params)):
                if not out or self.unsure(name, scope, env):
                    out.append([{"?*" + name}])
                return out
        if name and name.isupper() and len(self.shared_rows.get(name, ())) == 1:
            return [[{text} for text in row] for row in self.shared_rows[name]]
        return [[{"?*" + ast.unparse(node)}]]

    def texts(self, node, chain, used, env):
        """The strings a part can be; `?<source>` for what cannot be read."""
        self.step()
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.JoinedStr):
            return {"".join(v.value if isinstance(v, ast.Constant) else "*" for v in node.values)}
        built = self.built(node, chain, used, env)
        if built:
            return set().union(*(self.joined(node, pieces) for pieces in built))
        name = _last(node)
        if isinstance(node, ast.Name):
            scope, values = self.values(name, chain, used, env)
            out = set()
            for value, where, below, frame in values:
                out |= {"?" + name if text.startswith("?") else text
                        for text in self.texts(value, where, below, frame)}
            if out or (scope and (scope.values[name] or name in scope.params)):
                if self.unsure(name, scope, env):
                    out.add("?" + name)
                return out or {"?" + name}
        if name and name.isupper() and len(self.shared.get(name, ())) == 1:
            return set(self.shared[name])
        return {"?" + ast.unparse(node)}

    def built(self, node, chain, used, env):
        """For `a + b`, `"..." % x` and `"...".format(x)`: one list of pieces for each format string,
        a piece being the strings it can be. None for another expression."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return [[self.texts(node.left, chain, used, env), self.texts(node.right, chain, used, env)]]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            form, operands = node.left, node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            form, operands = node.func.value, node.args
        else:
            return None

        def hole(number, plain):
            if plain and number < len(operands):
                return self.texts(operands[number], chain, used, env)
            return {"?"}

        out = []
        for text in self.texts(form, chain, used, env):
            if text.startswith("?"):
                return None
            if isinstance(node, ast.BinOp):
                chunks, number = PERCENT.split(text), 0
                pieces = [{chunks[0]}]
                for key, kind, after in zip(chunks[1::3], chunks[2::3], chunks[3::3]):
                    if kind == "%":
                        pieces.append({"%"})
                    else:
                        pieces.append(hole(number, kind == "s" and not key))
                        number += 1
                    pieces.append({after})
            else:
                pieces, number = [], 0
                try:
                    fields = list(string.Formatter().parse(text))
                except ValueError:
                    return None
                for literal, field, spec, conversion in fields:
                    pieces.append({literal})
                    if field is None:
                        continue
                    index, number = (number, number + 1) if field == "" else (field, number)
                    plain = str(index).isdigit() and not spec and conversion in (None, "s")
                    pieces.append(hole(int(index) if plain else 0, plain))
            out.append(pieces)
        return out

    def joined(self, node, pieces):
        """The pieces in one string. A piece that cannot be read is `*` when literal text stands
        beside it; with no literal at all the whole expression is unreadable."""
        out = {("", False)}
        for piece in pieces:
            self.step(len(out) * len(piece))
            out = {(head + ("*" if tail.startswith("?") else tail),
                    literal or (not tail.startswith("?") and bool(tail.strip("*"))))
                   for head, literal in out for tail in piece}
        return {text if literal else "?" + ast.unparse(node) for text, literal in out}


def collect(src):
    """(file, function, path, line) for every path joined onto a data directory under `src`."""
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in sorted(Path(src).rglob("*.py"))
             if "__pycache__" not in p.parts and p.name != LIST.name}
    shared, rows = {}, {}
    for tree in trees.values():
        for into, found in zip((shared, rows), _constants(tree)):
            for key, value in found.items():
                into.setdefault(key, set()).add(value)
    reader = _Reader(shared, rows)
    sites = []
    for file, tree in trees.items():
        chains, own, reader.functions = _chains(tree)
        inner = set()

        def walk(node, chain, names, used):
            for child in ast.iter_child_nodes(node):
                here = {**used, **own.get(id(child), {})}
                if isinstance(child, (ast.BinOp, ast.Call)) and id(child) not in inner:
                    reader.steps = 0
                    try:
                        found = sorted(reader.paths(child, chain, here, {}) - {""})
                    except TooManySteps:
                        raise AssertionError(
                            "%s:%d: this path needs more than MAX_STEPS steps to read. Make the calls that lead "
                            "to it simpler, or raise the limit." % (file.relative_to(src).as_posix(), child.lineno)
                        ) from None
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
    "a parameter by position": 'def f(d):\n    return d / "new-thing.txt"\nf(ENGRAM_HOME{sub})',
    "a parameter by keyword": 'def f(x, d):\n    return d / "new-thing.txt"\nf(1, d=ENGRAM_HOME{sub})',
    "a parameter by default": 'def f(d=ENGRAM_HOME{sub}):\n    return d / "new-thing.txt"',
    "a keyword-only default": 'def f(*, d=ENGRAM_HOME{sub}):\n    return d / "new-thing.txt"',
    "a parameter of a method": 'class C:\n    def f(self, d):\n        return d / "new-thing.txt"\n'
                               'C().f(ENGRAM_HOME{sub})',
    "a parameter at the second call": 'def f(d):\n    return d / "new-thing.txt"\nf(ENGRAM_HOME / "other")\n'
                                      'f(ENGRAM_HOME{sub})',
    "a parameter passed on": 'def g(e):\n    return e / "new-thing.txt"\ndef f(d):\n    return g(d)\n'
                             'f(ENGRAM_HOME{sub})',
    "a parameter for the file name": 'def f(n):\n    return ENGRAM_HOME{sub} / n\nf("new-thing.txt")',
    "a returned directory": 'def d():\n    return ENGRAM_HOME{sub}\np = d() / "new-thing.txt"',
    "a returned path": 'def d(n):\n    return ENGRAM_HOME{sub} / n\np = d("new-thing.txt")',
    "a directory returned by a method": 'class C:\n    def d(self):\n        return ENGRAM_HOME{sub}\n'
                                        '    def f(self):\n        return self.d() / "new-thing.txt"',
    "a return through two functions": 'def a():\n    return ENGRAM_HOME{sub}\ndef b():\n    return a()\n'
                                      'p = b() / "new-thing.txt"',
    "the second definition of a name": 'if x:\n    def d():\n        return other\nelse:\n    def d():\n'
                                       '        return ENGRAM_HOME{sub}\np = d() / "new-thing.txt"',
    "the first definition of a name": 'if x:\n    def d():\n        return ENGRAM_HOME{sub}\nelse:\n    def d():\n'
                                      '        return other\np = d() / "new-thing.txt"',
    "a starred tuple in joinpath": 'P = ("new-thing.txt",)\np = (ENGRAM_HOME{sub}).joinpath(*P)',
    "a starred tuple in Path": 'P = ("new-thing.txt",)\np = Path(ENGRAM_HOME{sub}, *P)',
    "a starred list in join": 'P = ["new-thing.txt"]\np = os.path.join(ENGRAM_HOME{sub}, *P)',
    "a starred literal": 'p = Path(ENGRAM_HOME{sub}, *("new-thing.txt",))',
    "plus in a part": 'p = ENGRAM_HOME{sub} / ("new-" + "thing.txt")',
    "percent in a part": 'p = ENGRAM_HOME{sub} / ("%s.txt" % "new-thing")',
    "format in a part": 'p = ENGRAM_HOME{sub} / "{{}}.txt".format("new-thing")',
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
    'def f():\n    try:\n        g()\n    except E as d:\n        return d / "n"',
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


# ---------------------------------------------------------------- parameters, returns, built names

@pytest.mark.parametrize("part,expected", [
    ('"new-" + key + ".txt"', "new-*.txt"),
    ('".new-%s.txt" % sid', ".new-*.txt"),
    ('".new-%s-%03d.txt" % (sid, n)', ".new-*-*.txt"),
    ('"new-%(k)s.txt" % m', "new-*.txt"),
    ('"new-%d%%.txt" % n', "new-*%.txt"),
    ('"new-{}-{x:03d}.txt".format(sid, x=n)', "new-*-*.txt"),
    ('"{0}.txt".format(NAME)', "new-.txt"),
    ('"{n}.txt".format(n=NAME)', "*.txt"),
    ('NAME + key', "new-*"),
    ('key + ".new"', "*.new"),
    ('a + b', "?a + b"),
    ('a + f"{b}"', "?a + f'{b}'"),
    ('"" + a', "?'' + a"),
    ('"%s" % a', "?'%s' % a"),
    ('"{}".format(a)', "?'{}'.format(a)"),
    ('fmt % a', "?fmt % a"),
])
def test_a_built_part_is_read(tmp_path, part, expected):
    assert _scan(tmp_path, 'NAME = "new-"\np = ENGRAM_HOME / (%s)' % part) == [expected]


def test_a_built_name_held_in_a_name_is_read(tmp_path):
    assert _scan(tmp_path, 'def f(k):\n    n = "new-" + k + ".txt"\n    return ENGRAM_HOME / n') == ["new-*.txt"]


@pytest.mark.parametrize("source,expected", [
    # A call gives the parameters of that call, not those of every call.
    ('def p(n):\n    return ENGRAM_HOME / n\nq = p("a") / "c"\nr = p("b") / "d"',
     ["a", "a/c", "b", "b/d"]),
    ('def p(d, n="z"):\n    return d / n\nq = p(ENGRAM_HOME)\nr = p(ENGRAM_HOME / "a", "b")',
     ["a", "a/b", "a/z", "b", "z"]),
    # Inside the function itself the two parameters give every combination; a call does not.
    ('def j(d, n):\n    return d / n\np = j(j(ENGRAM_HOME, "a"), "b") / "z"',
     ["a", "a/a", "a/b", "a/b/z", "b"]),
    # A call that gives no value takes the default, not what another call gives.
    ('def p(d, n="z"):\n    return d / n\nq = p(ENGRAM_HOME) / "c"\nr = p(ENGRAM_HOME, "b")', ["b", "z", "z/c"]),
    # Inside its own argument a parameter does not take that argument.
    ('def f(d):\n    f(d / "x")\nf(ENGRAM_HOME)', ["x"]),
    # A parameter is followed back into its own arguments once, without a return to carry it.
    ('def f(d):\n    f(d / "x")\n    p = d / "n"\nf(ENGRAM_HOME)', ["n", "x", "x/n"]),
    ('def f(a, d):\n    return d / "n"\nf(*x, ENGRAM_HOME)', []),
    ('def f(a, d):\n    return d / "n"\nf(**x)', []),
    ('def f(d):\n    return d / "n"\nother.f(ENGRAM_HOME)', []),
    ('class C:\n    def f(self, d):\n        return d / "n"\nf(ENGRAM_HOME)', []),
])
def test_which_argument_reaches_which_parameter(tmp_path, source, expected):
    assert sorted(set(_scan(tmp_path, source))) == expected


@pytest.mark.parametrize("source,expected", [
    ('def f(d):\n    f(d)\n    return d / "n"\nf(ENGRAM_HOME)', "n"),
    ('def f(d):\n    f(d / "x")\n    return d / "n"\nf(ENGRAM_HOME)', "x/n"),
    ('def f(d):\n    g(d / "x")\ndef g(e):\n    f(e / "y")\n    p = e / "n"\nf(ENGRAM_HOME)', "x/n"),
    ('def f(d):\n    return f(d / "x")\np = f(ENGRAM_HOME) / "n"\nq = ENGRAM_HOME / "n"', "n"),
    ('def d(k):\n    return d(k) or ENGRAM_HOME\np = d(1) / "n"', "n"),
    ('def a():\n    return b() / "x"\ndef b():\n    return a() or ENGRAM_HOME\np = a() / "n"', "x/n"),
    ('def f(n):\n    f(n + "x")\n    return ENGRAM_HOME / n\nf("n")', "n"),
    ('def f(d):\n    y = f(d)\n    return y or d\np = f(ENGRAM_HOME) / "n"', "n"),
])
def test_functions_that_call_themselves_end(tmp_path, source, expected):
    assert expected in _scan(tmp_path, source)


@contextlib.contextmanager
def _in_time():
    """A lost guard fails here instead of running for hours."""
    def late(number, frame):
        pytest.fail("the collector did not end in time")

    before = signal.signal(signal.SIGALRM, late)
    signal.alarm(20)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


def test_many_calls_of_a_function_of_itself_end_in_time(tmp_path):
    calls = "".join('    f(d / "c%d")\n' % i for i in range(12))
    returns = " or ".join('r(e / "c%d")' % i for i in range(12))
    source = 'def f(d):\n%s    return d / "n"\nf(ENGRAM_HOME)\ndef r(e):\n    return %s\np = r(ENGRAM_HOME)' \
             % (calls, returns)
    with _in_time():
        assert "c0/n" in _scan(tmp_path, source)


@pytest.mark.parametrize("method,use", [
    ("resolve", '(ENGRAM_HOME / "b").resolve() / "new-thing.txt"'),
    ("join", 'os.path.join(ENGRAM_HOME, "b", "new-thing.txt")'),
])
def test_a_method_of_the_file_does_not_hide_the_call_of_that_name(tmp_path, method, use):
    source = 'class C:\n    def %s(self, *a):\n        return ENGRAM_HOME / "a"\np = %s' % (method, use)
    assert "b/new-thing.txt" in _scan(tmp_path, source)


@pytest.mark.parametrize("source,expected", [
    ('class C:\n    @classmethod\n    def f(cls, d):\n        return d / "n"\nC.f(ENGRAM_HOME)', ["n"]),
    ('def f(d, /):\n    return d / "n"\nf(ENGRAM_HOME)', ["n"]),
    ('async def f(d):\n    return d / "n"\nf(ENGRAM_HOME)', ["n"]),
    # the argument of the call and the value given inside the function both count
    ('def g(d):\n    if not d:\n        d = ENGRAM_HOME / "a"\n    return d\np = g(ENGRAM_HOME / "b") / "n"',
     ["a", "a/n", "b", "b/n"]),
    # a default is read where the function is defined, not inside it and not at the call
    ('d = ENGRAM_HOME\ndef g(x=d):\n    return x\ndef h():\n    d = 1\n    return g() / "n"', ["n"]),
    ('async def f(d=ENGRAM_HOME):\n    return d / "n"', ["n"]),
    ('d = ENGRAM_HOME\ndef g(x=d):\n    d = 1\n    return x\np = g() / "n"', ["n"]),
    ('d = ENGRAM_HOME\ndef f(x=d):\n    d = 1\n    return x / "n"', ["n"]),
    ('def f(d=ENGRAM_HOME, /):\n    return d / "n"', ["n"]),
    ('def f(*, d):\n    return d / "n"\nf(d=ENGRAM_HOME)', ["n"]),
    # every return counts, the first and the last
    ('def d(x):\n    if x:\n        return ENGRAM_HOME\n    return other\np = d(1) / "n"', ["n"]),
    ('def d(x):\n    if x:\n        return other\n    return ENGRAM_HOME\np = d(1) / "n"', ["n"]),
    # two definitions of one name both take the argument
    ('if x:\n    def f(d):\n        (d / "a").touch()\nelse:\n    def f(d):\n        (d / "b").touch()\nf(ENGRAM_HOME)',
     ["a", "b"]),
    # a function inside another sees the arguments of this call, not those of every call
    ('def outer(d):\n    def inner():\n        return d\n    return inner() / "n"\n'
     'p = outer(ENGRAM_HOME / "a") / "z"\nq = outer(ENGRAM_HOME / "b")', ["a", "a/n", "a/n/z", "b", "b/n"]),
])
def test_how_a_function_is_followed(tmp_path, source, expected):
    assert sorted(set(_scan(tmp_path, source))) == expected


@pytest.mark.parametrize("part,expected", [
    ('"%s-%s" % ("a", "b")', "a-b"),
    ('"{1}-{0}".format("a", "b")', "b-a"),
    # Python would write 'a' with quotes, or pad it: the operand itself is not the text
    ('"%r.x" % "a"', "*.x"),
    ('"{!r}.x".format("a")', "*.x"),
    ('"{:>4}.x".format("a")', "*.x"),
])
def test_which_operand_fills_which_field(tmp_path, part, expected):
    assert _scan(tmp_path, "p = ENGRAM_HOME / (%s)" % part) == [expected]


@pytest.mark.parametrize("source,expected", [
    ('def f():\n    p = ("a", "b")\n    return ENGRAM_HOME.joinpath(*p)', ["a/b"]),
    ('P = ("a",)\nif x:\n    P = ("b",)\np = ENGRAM_HOME.joinpath(*P)', ["a", "b"]),
])
def test_a_starred_name_gives_each_of_its_values(tmp_path, source, expected):
    assert sorted(_scan(tmp_path, source)) == expected


_GET = 'class C:\n    def get(self, name):\n        return ENGRAM_HOME / name\n'


@pytest.mark.parametrize("source,expected", [
    # `cfg` may be a plain dict: its `get` must not hide that nobody knows the name
    (_GET + 'cfg.get("a")', ["?name", "a"]),
    (_GET + 'cfg.get("a")\nC().get("b")', ["a", "b"]),
    # this call says what the name is, for its own result
    (_GET + 'p = cfg.get("a") / "c"', ["?name", "a", "a/c"]),
    (_GET + 'C.get("a")', ["a"]),
    (_GET + '    def g(self):\n        self.get("a")', ["a"]),
    (_GET + '    @classmethod\n    def g(cls):\n        cls.get("a")', ["a"]),
    (_GET + 'class D(C):\n    def g(self):\n        super().get("a")', ["a"]),
    ('def f(name):\n    return ENGRAM_HOME / name\nf("a")', ["a"]),
    # a default value is not a call
    ('class C:\n    def get(self, name="z"):\n        return ENGRAM_HOME / name\ncfg.get("a")', ["?name", "a", "z"]),
    # a parameter handed on is no value of its own: to the method itself, by an override, around a circle
    ('class C:\n    def get(self, name):\n        self.get(name)\n        return ENGRAM_HOME / name\ncfg.get("a")',
     ["?name", "a"]),
    (_GET + 'class D(C):\n    def get(self, name):\n        return super().get(name)\ncfg.get("a")', ["?name", "a"]),
    ('class C:\n    def get(self, name):\n        self.put(name)\n        return ENGRAM_HOME / name\n'
     '    def put(self, name):\n        self.get(name)\ncfg.get("a")', ["?name", "a"]),
    # handed on from a parameter that a sure call gives a value, through two functions in either order
    (_GET + '    def h(self, m):\n        self.g(m)\n    def g(self, n):\n        self.get(n)\n'
     'C().h("a")\ncfg.get("b")', ["a", "b"]),
    (_GET + '    def g(self, n):\n        self.get(n)\n    def h(self, m):\n        self.g(m)\n'
     'C().h("a")\ncfg.get("b")', ["a", "b"]),
    # handed on from a parameter that only an unknown object gives a value
    (_GET + '    def g(self, n):\n        self.get(n)\ncfg.g("a")', ["?name", "a"]),
    # the caller's parameter is meant, not the name of the module that it hides
    ('name = "x"\nclass C:\n    def get(self, name):\n        self.get(name)\n        return ENGRAM_HOME / name\n'
     'cfg.get("a")', ["?name", "a"]),
    # `self`, `cls` and `super()` of a class that has nothing to do with C, or of no class
    (_GET + 'class D:\n    def g(self):\n        self.get("a")', ["?name", "a"]),
    (_GET + 'class D:\n    @classmethod\n    def g(cls):\n        cls.get("a")', ["?name", "a"]),
    (_GET + 'class D:\n    def g(self):\n        super().get("a")', ["?name", "a"]),
    (_GET + '    def g(self):\n        super().get("a")', ["?name", "a"]),
    (_GET + 'def g(self):\n    self.get("a")', ["?name", "a"]),
    (_GET + 'class D:\n    pass\nD().get("a")', ["?name", "a"]),
    # two classes with the same base are not above or below each other
    ('class B:\n    pass\n' + _GET.replace("C:", "C(B):") + 'class D(B):\n    def g(self):\n        self.get("a")',
     ["?name", "a"]),
    # a class above, over one step and over two, and a base named through its module
    (_GET + 'class D(C):\n    def g(self):\n        self.get("a")', ["a"]),
    (_GET + 'class D(C):\n    pass\nclass E(D):\n    def g(self):\n        self.get("a")', ["a"]),
    (_GET + 'class D(C):\n    pass\nD().get("a")', ["a"]),
    (_GET + 'class D(m.C):\n    def g(self):\n        self.get("a")', ["a"]),
    # a class below: `self` may be one of those, but a C made here is not
    ('class B:\n    def g(self):\n        self.get("a")\n' + _GET.replace("C:", "C(B):"), ["a"]),
    ('class B:\n    pass\n' + _GET.replace("C:", "C(B):") + 'B().get("a")', ["?name", "a"]),
    # a function inside a method belongs to the class of the method, and an inner class to itself
    (_GET + '    def g(self):\n        def h():\n            self.get("a")', ["a"]),
    (_GET + '    class D:\n        def g(self):\n            self.get("a")', ["?name", "a"]),
    # bases that go round end
    (_GET.replace("C:", "C(D):") + 'class D(C):\n    pass\nD().get("a")', ["a"]),
    # a value made from the parameter itself: at once, through a name, in an f-string, around a circle
    (_GET.replace("return", 'self.get(name + ".b")\n        return') + 'cfg.get("a")',
     ["*.b", "*.b.b", "?name", "a", "a.b", "a.b.b"]),
    (_GET.replace("return", 'n = name + ".b"\n        self.get(n)\n        return') + 'cfg.get("a")',
     ["*.b", "?name", "a", "a.b"]),
    (_GET.replace("return", 'self.get(f"{name}.b")\n        return') + 'cfg.get("a")', ["*.b", "?name", "a"]),
    (_GET.replace("return", 'self.put(name + ".b")\n        return')
     + '    def put(self, n):\n        self.get(n)\ncfg.get("a")',
     ["*.b", "?name", "a", "a.b"]),
    # a value made from the parameter of another function is one more name, and it is seen
    (_GET + '    def g(self, stem):\n        self.get(stem + ".b")\ncfg.get("a")', ["*.b", "a"]),
    # one real value is enough beside one made from the parameter itself, in either order
    (_GET.replace("return", 'self.get(name + ".b")\n        return')
     + '    def g(self):\n        self.get("a")', ["a", "a.b", "a.b.b"]),
    (_GET.replace("return", 'self.get(name + ".b")\n        return') + 'C().get("a")', ["a", "a.b", "a.b.b"]),
    # the same for a starred parameter
    ('class C:\n    def get(self, parts):\n        return ENGRAM_HOME.joinpath(*parts)\ncfg.get(("a", "b"))',
     ["?*parts", "a/b"]),
    ('class C:\n    def get(self, parts):\n        return os.path.join(ENGRAM_HOME, *parts)\ncfg.get(("a", "b"))',
     ["?*parts", "a/b"]),
    ('class C:\n    def get(self, parts):\n        return ENGRAM_HOME.joinpath(*parts)\nC().get(("a", "b"))', ["a/b"]),
])
def test_a_call_on_an_unknown_object_leaves_the_name_unknown(tmp_path, source, expected):
    assert sorted(set(_scan(tmp_path, source))) == expected


@pytest.mark.parametrize("source", [
    # each function calls the one below it four times: four times the work for each step
    'def f0(d):\n    return d / "n"\n' + "".join(
        "def f%d(d):\n" % i + "".join('    f%d(d / "c%d")\n' % (i - 1, j) for j in range(4)) for i in range(1, 12)
    ) + "f11(ENGRAM_HOME)",
    # few expressions, but the strings they make multiply
    'def w(d, n, k):\n    w(d / n, k, n)\n    w(d / k, n, k)\n    w(d, n + k, k + n)\n    return d / n / k\n'
    'w(ENGRAM_HOME, "a", "b")',
    # one short expression, 60 ** 6 strings
    'def f(n):\n    return ENGRAM_HOME / (n + n + n + n + n + n)\n' + "".join('f("%d-")\n' % i for i in range(60)),
    # what a starred name holds, where every way ends at something that cannot be read
    'def f0(p):\n    return ENGRAM_HOME.joinpath(*p)\n' + "".join(
        "def f%d(p):\n" % i + "    f%d(p)\n" % (i - 1) * 4 for i in range(1, 14)) + 'f13(other)',
    'a = other\nENGRAM_HOME.joinpath(*a)\n' + "a = a\n" * 28,
])
def test_a_path_that_takes_too_long_fails_with_its_line(tmp_path, source):
    with _in_time():
        with pytest.raises(AssertionError, match=r"planted\.py:2: this path needs more than MAX_STEPS"):
            _scan(tmp_path, source)


def test_a_parameter_is_not_read_as_the_constant_of_another_module(tmp_path):
    (tmp_path / "other.py").write_text('NAME = "shared"\n', encoding="utf-8")
    assert _scan(tmp_path, 'def f(NAME):\n    return ENGRAM_HOME / NAME') == ["?NAME"]


def test_a_starred_parameter_is_not_read_as_the_constant_of_another_module(tmp_path):
    (tmp_path / "other.py").write_text('PARTS = ("d", "a.json")\n', encoding="utf-8")
    assert _scan(tmp_path, 'def f(PARTS):\n    return ENGRAM_HOME.joinpath(*PARTS)') == ["?*PARTS"]


def test_a_starred_name_of_this_file_is_not_read_as_the_constant_of_another_module(tmp_path):
    (tmp_path / "other.py").write_text('PARTS = ("d", "a.json")\n', encoding="utf-8")
    source = 'def f():\n    PARTS = PARTS\n    return ENGRAM_HOME.joinpath(*PARTS)'
    assert _scan(tmp_path, source) == ["?*PARTS"]


def test_a_format_string_that_cannot_be_read_gives_nothing_readable(tmp_path):
    assert _scan(tmp_path, 'p = ENGRAM_HOME / (cfg["%s"] % "a")') == ["?cfg['%s'] % 'a'"]


def test_a_keyword_does_not_reach_a_positional_only_parameter(tmp_path):
    assert _scan(tmp_path, 'def f(d, /, **k):\n    return d / "n"\nf(1, d=ENGRAM_HOME)') == []


def test_the_limit_holds_for_each_path_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "MAX_STEPS", 20)
    assert len(_scan(tmp_path, "".join('p = ENGRAM_HOME / "a%d"\n' % i for i in range(40)))) == 40


def test_a_starred_constant_with_two_values_is_not_read(tmp_path):
    (tmp_path / "one.py").write_text('STATE_PARTS = ("d", "a.json")\n', encoding="utf-8")
    (tmp_path / "two.py").write_text('STATE_PARTS = ("d", "b.json")\n', encoding="utf-8")
    assert _scan(tmp_path, "p = ENGRAM_HOME.joinpath(*one.STATE_PARTS)") == ["?*one.STATE_PARTS"]


def test_a_starred_constant_of_another_module_is_read(tmp_path):
    (tmp_path / "names.py").write_text('STATE_PARTS = ("d", "a.json")\n', encoding="utf-8")
    assert _scan(tmp_path, "p = ENGRAM_HOME.joinpath(*names.STATE_PARTS)") == ["d/a.json"]


def test_a_starred_name_that_cannot_be_read_is_a_finding(tmp_path):
    assert _scan(tmp_path, "p = ENGRAM_HOME.joinpath(*parts)") == ["?*parts"]


# ---------------------------------------------------------------- small rules

def test_a_local_name_spelled_like_the_data_directory_keeps_its_value(tmp_path):
    source = 'def f():\n    data_dir = ENGRAM_HOME / "a"\n    p = data_dir / "n"'
    assert _scan(tmp_path, source) == ["a", "a/n"]


def test_a_constant_with_two_values_is_not_read(tmp_path):
    (tmp_path / "one.py").write_text('STATE_NAME = "a.json"\n', encoding="utf-8")
    (tmp_path / "two.py").write_text('STATE_NAME = "b.json"\n', encoding="utf-8")
    assert _scan(tmp_path, "p = ENGRAM_HOME / names.STATE_NAME") == ["?names.STATE_NAME"]


# One for each form the docstring names as not seen. Each source writes new-thing.txt in real Python.
NOT_SEEN = {
    "the home directory": 'p = Path.home() / ".engram" / "new-thing.txt"',
    "dirname": 'p = os.path.join(os.path.dirname(ENGRAM_HOME / "a"), "new-thing.txt")',
    "a starred argument beside a readable one": 'def f(n):\n    return ENGRAM_HOME / n\nf("a")\nf(*("new-thing.txt",))',
    "with_name": 'p = (ENGRAM_HOME / "a").with_name("new-thing.txt")',
    "with_suffix": 'p = (ENGRAM_HOME / "new-thing").with_suffix(".txt")',
    "string addition": 'p = str(ENGRAM_HOME) + "/new-thing.txt"',
    "percent": 'p = "%s/new-thing.txt" % ENGRAM_HOME',
    "format": 'p = "{}/new-thing.txt".format(ENGRAM_HOME)',
    "f-string": 'p = f"{ENGRAM_HOME}/new-thing.txt"',
    "subscript": 'p = cfg["data_dir"] / "new-thing.txt"',
    "parent": 'p = (ENGRAM_HOME / "a.db").parent / "new-thing.txt"',
    "environment held elsewhere": 'e = os.environ\np = Path(e["ENGRAM_HOME"]) / "new-thing.txt"',
    "a constructor": 'class C:\n    def __init__(self, d):\n        self.p = d / "new-thing.txt"\nC(ENGRAM_HOME)',
    "a function handed over": 'def f(d):\n    return d / "new-thing.txt"\nrun(f, ENGRAM_HOME)',
    "a lambda": 'f = lambda d: d / "new-thing.txt"\nf(ENGRAM_HOME)',
    "another name of the function": 'def f(d):\n    return d / "new-thing.txt"\ng = f\ng(ENGRAM_HOME)',
    "a method called on its class": 'class C:\n    def f(self, d):\n        return d / "new-thing.txt"\n'
                                    'C.f(C(), ENGRAM_HOME)',
    "a starred directory in join": 'P = (ENGRAM_HOME, "new-thing.txt")\np = os.path.join(*P)',
    "a starred directory in Path": 'P = (ENGRAM_HOME, "new-thing.txt")\np = Path(*P)',
    "a property": 'class C:\n    @property\n    def d(self):\n        return ENGRAM_HOME\n    def f(self):\n'
                  '        return self.d / "new-thing.txt"',
    "a starred argument": 'def f(d):\n    return d / "new-thing.txt"\nf(*(ENGRAM_HOME,))',
    "yielded by a function": 'def d():\n    yield ENGRAM_HOME\nfor p in map(str, d()):\n    q = d() / "new-thing.txt"',
    "awaited": 'async def d():\n    return ENGRAM_HOME\nasync def f():\n    p = await d() / "new-thing.txt"',
    "and": 'p = (other and ENGRAM_HOME) / "new-thing.txt"',
    "a file name returned by a function": 'def n():\n    return "new-thing.txt"\np = ENGRAM_HOME / n()',
    "plus as the directory": 'p = (ENGRAM_HOME / ("a" + x)).parent / "new-thing.txt"',
    "attribute": 'class C:\n    def f(self):\n        self.d = ENGRAM_HOME / "a"\n'
                 '        return self.d / "new-thing.txt"',
    "unpacking": 'd, e = ENGRAM_HOME / "a", 1\np = d / "new-thing.txt"',
    "loop": 'for d in (ENGRAM_HOME / "a",):\n    p = d / "new-thing.txt"',
    "with": 'with scope(ENGRAM_HOME / "a") as d:\n    p = d / "new-thing.txt"',
    "walrus": 'if (d := ENGRAM_HOME / "a"):\n    p = d / "new-thing.txt"',
    "augmented": 'd = ENGRAM_HOME\nd /= "new-thing.txt"',
    "nonlocal": 'def f():\n    d = None\n    def g():\n        nonlocal d\n        d = ENGRAM_HOME\n    g()\n'
                '    return d / "new-thing.txt"',
    "a value beside a literal": 'n = "a.json"\nfor n in ("new-thing.txt",):\n    p = ENGRAM_HOME / n',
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


def test_a_function_of_another_module_is_not_followed(tmp_path):
    (tmp_path / "names.py").write_text('def state_dir():\n    return ENGRAM_HOME / "a"\n'
                                       'def write(d):\n    return d / "new-thing.txt"\n', encoding="utf-8")
    for source in ('from names import state_dir\np = state_dir() / "new-thing.txt"',
                   'import names\np = names.state_dir() / "new-thing.txt"',
                   'from names import write\nwrite(ENGRAM_HOME)'):
        assert _scan(tmp_path, source) == ["a"]  # the site of names.py itself


def test_a_call_in_this_file_stands_for_the_calls_from_other_files(tmp_path):
    (tmp_path / "other.py").write_text('import planted\nplanted.write("new-thing.txt")\n', encoding="utf-8")
    assert _scan(tmp_path, 'def write(n):\n    return ENGRAM_HOME / n\nwrite("a")') == ["a", "a"]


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


MIND_ID = r"(?!unknown/)[a-z0-9][a-z0-9_-]{0,63}"


def in_state_folder(path, entry, ending=None):
    """`path` is the file of an entry whose `where` is `state/`, as the state module lays it out."""
    if entry["where"] != "state/":
        return False
    name = "%s.%s" % (entry["name"], ending or {"json": "json", "rows": "jsonl"}[entry["shape"]])
    folder = "state/seat/" if entry["scope"] == "seat" else r"state/minds/%s/(main|helper-%s)/" % (MIND_ID, MIND_ID)
    return re.fullmatch(folder + re.escape(name), path) is not None


def covering_entry(path, states):
    for e in states:
        if fits(path, e) or in_state_folder(path, e):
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
        return any(fits(name[:-len(".lock")], e) or in_state_folder(name, e, "lock") for e in states)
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


LAYOUT_STATES = [{"name": "%s-%s" % (scope, shape), "scope": scope, "shape": shape, "where": "state/"}
                 for scope in ("seat", "mind") for shape in ("json", "rows")]


def test_the_files_the_state_module_makes_are_covered(tmp_path):
    """The layout is written a second time in `in_state_folder`; this holds it to the module."""
    from engram_state import SEAT, Mind, StateStore
    store = StateStore(tmp_path, states=LAYOUT_STATES)
    for entry in LAYOUT_STATES:
        for mind in ([SEAT] if entry["scope"] == "seat" else [Mind("s1"), Mind("s1", "a1")]):
            if entry["shape"] == "json":
                store.write(entry["name"], mind, {"k": 1})
            else:
                store.append(entry["name"], mind, {"k": 1})
    made = created_files(tmp_path)
    locks = [name for name in made if name.endswith(".lock")]
    assert len(locks) == 6 and len(made) == 12  # two seat states, two mind states in two leaves
    for name in made:
        entry = covering_entry(name, LAYOUT_STATES)
        if name in locks:
            assert entry is None and companion_of_known(name, LAYOUT_STATES, []), name
        else:
            assert entry["name"] == Path(name).stem, name


@pytest.mark.parametrize("name", [
    "state/minds/s1/main/new-thing.json",
    "state/minds/s1/main/new-thing.lock",
    "state/minds/s1/main/mind-json.jsonl",
    "state/minds/s1/main/mind-json.txt",
    "state/minds/s1/main/mind-json.json.lock",
    "state/minds/s1/main/seat-json.json",
    "state/minds/s1/main/deeper/mind-json.json",
    "state/minds/s1/other/mind-json.json",
    "state/minds/BAD ID/main/mind-json.json",
    "state/minds/unknown/main/mind-json.json",
    "state/minds/" + "a" * 65 + "/main/mind-json.json",
    "state/minds/s1/helper-" + "a" * 65 + "/mind-json.json",
    "state/minds/s1/helper-/mind-json.json",
    "state/minds/s1/helper-unknown/mind-json.json",
    "state/minds/s1/helper/mind-json.json",
    "state/minds/s1/helpers-a1/mind-json.json",
    "state/minds/s1/mind-json.json",
    "state/seat/mind-json.json",
    "state/seat/mind-json.lock",
    "state/mind-json.json",
    "mind-json.json",
])
def test_a_file_the_state_module_does_not_make_is_not_covered(name):
    assert covering_entry(name, LAYOUT_STATES) is None
    assert not companion_of_known(name, LAYOUT_STATES, [])


def test_live_a_new_file_beside_a_declared_one_in_the_state_folder_fails(tmp_path):
    problems, _ = _live(tmp_path, """
        d = os.path.join(os.environ["ENGRAM_HOME"], "state", "minds", "s1", "main")
        os.makedirs(d)
        for name in ("transcript-path.json", "transcript-path.lock", "new-thing.json"):
            open(os.path.join(d, name), "w").close()
    """)
    assert len(problems) == 2 and all("main/new-thing.json" in p for p in problems), problems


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


@pytest.mark.parametrize("call", ["os.rename", "os.replace", "os.link"])
@pytest.mark.parametrize("into", [True, False], ids=["into it", "out of it"])
def test_live_both_ends_of_a_rename_or_link_are_checked(tmp_path, call, into):
    real = tmp_path / "stands-for-the-real-home"
    real.mkdir()
    (real / "secret").write_text("s", encoding="utf-8")
    problems, _ = _live(tmp_path, """
        mine = os.path.join(os.environ["TMPDIR"], "mine")
        open(mine, "w").close()
        there = os.path.join(%r, "secret")
        try:
            %s(*%s)
        except OSError:
            pass
        if os.path.exists(mine):
            os.remove(mine)
    """ % (str(real), call, "(mine, there)" if into else "(there, mine + '2')"), protected=[real])
    assert len([p for p in problems if "reached the real data directory" in p]) == 2, problems
    assert (real / "secret").read_text(encoding="utf-8") == "s"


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


# ---------------------------------------------------------------- a mind state says what a loss means

LOSS_FIELDS = ("lost", "when_missing")


def loss_problems(states):
    """The mind states under `state/` that do not say what is lost when their folder goes, and what
    the reader does then."""
    return ["%s: %s" % (e["name"], field)
            for e in states if e["scope"] == "mind" and e["where"] == "state/"
            for field in LOSS_FIELDS if not (isinstance(e.get(field), str) and e[field].strip())]


def test_every_mind_state_under_state_says_what_a_loss_means():
    states = load_states()
    assert any(e["scope"] == "mind" and e["where"] == "state/" for e in states)
    assert loss_problems(states) == []


@pytest.mark.parametrize("value", [None, "", "  ", 5, ["words"]], ids=["absent", "empty", "blank", "number", "list"])
@pytest.mark.parametrize("field", LOSS_FIELDS)
def test_a_mind_state_without_a_loss_field_is_refused(field, value):
    entry = {"name": "new-thing", "scope": "mind", "where": "state/", "lost": "words", "when_missing": "words"}
    assert loss_problems([entry]) == []
    if value is None:
        del entry[field]
    else:
        entry[field] = value
    assert loss_problems([entry]) == ["new-thing: %s" % field]


def test_other_entries_need_no_loss_fields():
    assert loss_problems([{"name": "a", "scope": "seat", "where": "state/"},
                          {"name": "b", "scope": "mind", "where": "b.json"}]) == []


# ---------------------------------------------------------------- a mind state that may lack a record

def without_record_problems(states):
    """The entries whose `without_record` is not allowed: it is a sentence, on a mind state under `state/`."""
    return ["%s: without_record" % e["name"] for e in states if "without_record" in e and not (
        e["scope"] == "mind" and e["where"] == "state/"
        and isinstance(e["without_record"], str) and e["without_record"].strip())]


def test_without_record_is_only_on_mind_states_under_state():
    assert without_record_problems(load_states()) == []


def _may_lack(**kw):
    return dict({"name": "new-thing", "scope": "mind", "where": "state/", "without_record": "words"}, **kw)


def test_a_mind_state_under_state_may_have_it():
    assert without_record_problems([_may_lack(), {"name": "other", "scope": "seat", "where": "state/"}]) == []


@pytest.mark.parametrize("change", [{"scope": "seat"}, {"where": "new-thing.json"}, {"without_record": ""},
                                    {"without_record": "  "}, {"without_record": 5}, {"without_record": None},
                                    {"without_record": ["words"]}],
                         ids=["seat", "old-path", "empty", "blank", "number", "null", "list"])
def test_a_wrong_without_record_is_refused(change):
    assert without_record_problems([_may_lack(**change)]) == ["new-thing: without_record"]
