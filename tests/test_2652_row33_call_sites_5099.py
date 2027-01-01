"""Row 33 of docs/internal/2652-migration-ledger.md says the shared hook opener
`connect_regular_ro` is `behind-flag`: every caller reaches the live store through it only
when its owner flag is OFF (#5099, part of #2652). That classification is a claim about a
SET of call sites, and nothing keeps a list of members true, so this module generates the
list from the shipped source on every run and fails on any live-store call site that is
neither in a named flag-OFF shape nor a named special.

The population is every tracked `*.py` under `src/engram`, parsed with `ast` (no text
match). A site is an `ast.Call` whose callee is the Name `connect_regular_ro`, a Name bound
to it by `from ... import connect_regular_ro as <alias>`, or an Attribute whose last
identifier is `connect_regular_ro` (`_hooklib.connect_regular_ro(...)`). The opener's own
`def` is not a site. Not covered: a call through a variable the opener was assigned to
(`x = connect_regular_ro; x(...)`), `getattr`, and code outside `src/engram`.

Each site gets a key (repo-relative path, enclosing qualified function name, 1-based
ordinal among the sites of that function in source order). `NAMED_SITES` maps every key to
exactly one entry of a CLOSED shape set; the main cell compares the generated key set with
the table's, then checks that the recorded shape really holds for that site's AST.

THE SHAPES (each a small predicate over the AST; the table cannot assert a gate that is not
there, because the predicate is evaluated against the site):

  ifexp-orelse          the call is the flag-OFF arm of an `ast.IfExp` whose test is an
                        owner gate: `_owner_conn() if owner else connect_regular_ro(...)`.
  if-else-branch        the call sits in the flag-OFF branch of an `ast.If` whose test is an
                        owner gate: the `else` of `if owner:`, the body of `if not owner:`.
  early-return-guard    an earlier statement, in a block that encloses the call, is an
                        `ast.If` with a positive owner-gate test whose body ALWAYS ends in
                        return or raise (a recursive check through if/else, try/except/
                        finally and with, not a look at the last statement).
  no-supplied-connection  the call is in the body of `if <n>:` where `<n> = <p> is None`
                        and `<p>` is a parameter of the function (`_hooklib._focused_ids`:
                        `owned = read_conn is None`; the caller supplied no connection).
                        The shape names the structure; that each caller passes its owner
                        connection when the flag is ON is read off the callers, not here.
  gated-by-sole-caller  the call is in a module-level function F, and across the whole
                        scanned population F has exactly ONE reference outside its own def
                        (a Call or a bare Name/Attribute load; an import of F counts as a
                        reference and so does passing F as a callback), that one reference
                        is a Call classified flag-OFF by ifexp-orelse, if-else-branch or
                        early-return-guard in ITS enclosing function (depth one: no
                        chains), and F holds no other unguarded path to the opener.
  special               a non-empty reason string; the closed list is exactly four.

OWNER GATE and POLARITY. A gate is (a) a call to a helper in `GATE_HELPERS`
(`_owner_active`, `_owner_reads_enabled`: the two the 21 real sites use), by name or through
an attribute, or (b) a local name of the SAME function whose every binding in that function is
`name = <gate helper>(...)` (`owner = _owner_active()`). Nothing else is a gate: a helper or a
variable that merely has `owner` or `owned` in its name (`_owner_read_failed()`,
`owner_failed`, `owned = read_conn is None`), a parameter named `owner`, a local that is also
bound some other way, a local assigned in another function, and a helper named but not called.
The recognised polarity forms are the bare gate (positive) and `not <gate>` (negated, flips);
a compound test (`and`/`or`), a comparison and a constant give no polarity, so a site under one
is not recognised. A comparison against a falsy constant was searched for in the hook sources
and none gates a site. The flag-OFF branch is the else of a positive gate and the body of a
negated gate; a call in the flag-ON branch is never recognised.

SPECIALS are named, not exempt. Each carries a `special_shape` the scanner still reads off the
site's AST: a flag-OFF shape (the session-start `user_version` guard holds if-else-branch, the
surface liveness probe holds early-return-guard); for the session-start probe (#5318), that the
call is in the body of `if state == "down":` (no reader's flag gates it: once the probe runs, which
needs a socket file or some owner flag on, and it concludes the owner is down, it reads the store); or, for the attached-pack read, that its
`uri_params` argument is a string constant naming `immutable=1`. The last does not prove the
first argument is a pack path; that part is the reason string's claim.

What is NOT checked: that a flag is OFF when it cannot be read (the helpers read OFF then, and
the cell does not run them); that the callers of `_focused_ids` pass their owner connection.
"""
import ast
import functools
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC_ROOT = "src/engram"
OPENER = "connect_regular_ro"
OPENER_DEF_PATH = "src/engram/hooks/claude/_hooklib.py"

NO_SHAPE = "no-shape"
SHAPES = (
    "ifexp-orelse",
    "if-else-branch",
    "early-return-guard",
    "no-supplied-connection",
    "gated-by-sole-caller",
)
SPECIAL = "special"
CLOSED_SHAPES = SHAPES + (SPECIAL,)
# what a special may be checked against: a flag-OFF shape, or the attached-pack opener argument
ATTACHED_PACK_URI = "attached-pack-uri"
OWNER_DOWN_BRANCH = "owner-down-branch"
SPECIAL_CHECKS = SHAPES + (ATTACHED_PACK_URI, OWNER_DOWN_BRANCH)

# The gate helpers the 21 real sites use (directly, or through a local assigned from one).
# A rename of one is a visible edit here, and a red cell until it is made.
GATE_HELPERS = frozenset({"_owner_reads_enabled", "_owner_active"})


# ========================================================================== the scanner


@dataclass
class Module:
    path: str
    tree: object
    parents: dict
    aliases: frozenset  # names bound to the opener by `from ... import connect_regular_ro [as x]`
    gate_cache: dict = field(default_factory=dict)


@dataclass
class Site:
    module: Module
    call: object
    func: object  # innermost enclosing def, or None at module level
    qualname: str
    ordinal: int

    @property
    def key(self):
        return (self.module.path, self.qualname, self.ordinal)


_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def parse_module(source, path):
    tree = ast.parse(source, filename=path)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    aliases = {OPENER}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name == OPENER:
                    aliases.add(a.asname or a.name)
    return Module(path, tree, parents, frozenset(aliases))


def _is_opener_callee(func, module):
    if isinstance(func, ast.Name):
        return func.id in module.aliases
    if isinstance(func, ast.Attribute):
        return func.attr == OPENER
    return False


def _scope_of(node, module):
    """(innermost enclosing def or None, dotted qualified name or '<module>')."""
    names, func = [], None
    cur = module.parents.get(node)
    while cur is not None:
        if isinstance(cur, _FUNCS + (ast.ClassDef,)):
            names.append(cur.name)
            if func is None and isinstance(cur, _FUNCS):
                func = cur
        cur = module.parents.get(cur)
    return func, (".".join(reversed(names)) if names else "<module>")


def _sites_of_module(module):
    found = []
    for node in ast.walk(module.tree):
        if isinstance(node, ast.Call) and _is_opener_callee(node.func, module):
            func, qualname = _scope_of(node, module)
            found.append((qualname, node.lineno, node.col_offset, node, func))
    found.sort(key=lambda t: (t[0], t[1], t[2]))
    sites, counts = [], {}
    for qualname, _l, _c, node, func in found:
        counts[qualname] = counts.get(qualname, 0) + 1
        sites.append(Site(module, node, func, qualname, counts[qualname]))
    sites.sort(key=lambda s: (s.call.lineno, s.call.col_offset))
    return sites


def find_sites(source, path):
    return _sites_of_module(parse_module(source, path))


def find_definitions(source, path):
    """`[path]` once per `def connect_regular_ro` in the source."""
    tree = ast.parse(source, filename=path)
    return [path for n in ast.walk(tree) if isinstance(n, _FUNCS) and n.name == OPENER]


class Population:
    """Every scanned module, plus an index of every reference to a name."""

    def __init__(self, modules):
        self.modules = list(modules)
        self._refs = {}
        for module in self.modules:
            for node in ast.walk(module.tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    self._refs.setdefault(node.id, []).append((module, node))
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                    self._refs.setdefault(node.attr, []).append((module, node))
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        self._refs.setdefault(a.name, []).append((module, node))

    @classmethod
    def from_sources(cls, mapping):
        return cls([parse_module(src, path) for path, src in mapping.items()])

    def refs(self, name):
        return self._refs.get(name, [])


def _ancestors(node, module):
    cur = module.parents.get(node)
    while cur is not None:
        yield cur
        cur = module.parents.get(cur)


# ---- owner gate and polarity


def _last_identifier(expr):
    if isinstance(expr, ast.Call):
        expr = expr.func
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _is_helper_call(expr):
    return isinstance(expr, ast.Call) and _last_identifier(expr) in GATE_HELPERS


def _scope_root(node, module):
    for anc in _ancestors(node, module):
        if isinstance(anc, _FUNCS):
            return anc
    return module.tree


def _scope_nodes(scope):
    """The nodes of one scope, not descending into nested defs, classes or lambdas."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, _FUNCS + (ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(n))


def _gate_locals(scope, module):
    """Names of `scope` that are owner gates: every binding of the name in this scope is
    `name = <gate helper>(...)`. A parameter, a loop or with target, an augmented or
    walrus assignment, or a second assignment from anything else disqualifies the name."""
    cached = module.gate_cache.get(scope)
    if cached is not None:
        return cached
    good, bad = set(), set()
    if isinstance(scope, _FUNCS):
        a = scope.args
        bad.update(x.arg for x in a.posonlyargs + a.args + a.kwonlyargs)
        bad.update(x.arg for x in (a.vararg, a.kwarg) if x is not None)
    for n in _scope_nodes(scope):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            par = module.parents.get(n)
            if isinstance(par, ast.Assign) and len(par.targets) == 1 and par.targets[0] is n and _is_helper_call(par.value):
                good.add(n.id)
            else:
                bad.add(n.id)
    module.gate_cache[scope] = good - bad
    return module.gate_cache[scope]


def _is_gate_ref(expr, gates):
    """A call to a gate helper, or a local of the same function that is one (see _gate_locals)."""
    if _is_helper_call(expr):
        return True
    return isinstance(expr, ast.Name) and expr.id in gates


def _polarity(test, gates):
    """True: the test is a bare gate. False: it is `not <gate>`. None: anything else."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _polarity(test.operand, gates)
        return None if inner is None else (not inner)
    return True if _is_gate_ref(test, gates) else None


def _in_flag_off_branch(call, module, kind):
    """`call` sits in the flag-OFF branch of an owner-gated `kind` (ast.IfExp or ast.If)
    between it and its enclosing def."""
    child = call
    for cur in _ancestors(call, module):
        if isinstance(cur, _FUNCS):
            return False
        if isinstance(cur, kind):
            pol = _polarity(cur.test, _gate_locals(_scope_root(cur, module), module))
            if pol is not None:
                off = cur.orelse if pol else cur.body
                if isinstance(off, list):
                    if any(child is s for s in off):
                        return True
                elif child is off:
                    return True
        child = cur
    return False


def _stmt_exits(stmt):
    if isinstance(stmt, (ast.Return, ast.Raise)):
        return True
    if isinstance(stmt, ast.If):
        return _always_exits(stmt.body) and bool(stmt.orelse) and _always_exits(stmt.orelse)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _always_exits(stmt.body)
    if isinstance(stmt, ast.Try):
        if _always_exits(stmt.finalbody):
            return True
        normal = _always_exits(stmt.body) or _always_exits(stmt.orelse)
        return normal and all(_always_exits(h.body) for h in stmt.handlers)
    return False


def _always_exits(stmts):
    return any(_stmt_exits(s) for s in stmts)


def _early_return_guard(call, module):
    child = call
    for cur in _ancestors(call, module):
        for fld in ("body", "orelse", "finalbody"):
            block = getattr(cur, fld, None)
            if isinstance(block, list) and any(child is s for s in block):
                for earlier in block[: [i for i, s in enumerate(block) if s is child][0]]:
                    if (
                        isinstance(earlier, ast.If)
                        and _polarity(earlier.test, _gate_locals(_scope_root(earlier, module), module)) is True
                        and _always_exits(earlier.body)
                    ):
                        return True
        if isinstance(cur, _FUNCS):
            return False  # the def's own body was the last block to read
        child = cur
    return False


def _no_supplied_connection(site):
    func, module = site.func, site.module
    if func is None:
        return False
    params = {a.arg for a in func.args.posonlyargs + func.args.args + func.args.kwonlyargs}
    bound = set()  # names assigned `<param> is None`
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Compare)
            and len(node.value.ops) == 1
            and isinstance(node.value.ops[0], ast.Is)
            and isinstance(node.value.left, ast.Name)
            and node.value.left.id in params
            and isinstance(node.value.comparators[0], ast.Constant)
            and node.value.comparators[0].value is None
        ):
            bound.add(node.targets[0].id)
    child = site.call
    for cur in _ancestors(site.call, module):
        if cur is func:
            return False
        if (
            isinstance(cur, ast.If)
            and isinstance(cur.test, ast.Name)
            and cur.test.id in bound
            and any(child is s for s in cur.body)
        ):
            return True
        child = cur
    return False


def _basic_flag_off(call, module):
    """The three shapes that need only the call's own function: ifexp-orelse, if-else-branch and
    early-return-guard."""
    out = []
    if _in_flag_off_branch(call, module, ast.IfExp):
        out.append("ifexp-orelse")
    if _in_flag_off_branch(call, module, ast.If):
        out.append("if-else-branch")
    if _early_return_guard(call, module):
        out.append("early-return-guard")
    return out


def _sole_caller_gated(site, population):
    func, module = site.func, site.module
    if func is None or not isinstance(module.parents.get(func), ast.Module):
        return False
    refs = []
    for ref_module, node in population.refs(func.name):
        if ref_module is module and any(a is func for a in _ancestors(node, module)):
            continue  # inside F's own def
        refs.append((ref_module, node))
    if len(refs) != 1:
        return False
    ref_module, node = refs[0]
    if isinstance(node, ast.ImportFrom):
        return False
    caller = ref_module.parents.get(node)
    if not (isinstance(caller, ast.Call) and caller.func is node):
        return False
    caller_func, _ = _scope_of(caller, ref_module)
    if caller_func is None or not _basic_flag_off(caller, ref_module):
        return False
    # F holds no other unguarded path to the opener
    for other in _sites_of_module(module):
        if other.call is site.call or not any(a is func for a in _ancestors(other.call, module)):
            continue
        if not _basic_flag_off(other.call, module):
            return False
    for n in ast.walk(func):
        if isinstance(n, ast.Name) and n.id in module.aliases or isinstance(n, ast.Attribute) and n.attr == OPENER:
            par = module.parents.get(n)
            if not (isinstance(par, ast.Call) and par.func is n):
                return False
    return True


def shapes_holding(site, population=None):
    population = population or Population([site.module])
    holds = _basic_flag_off(site.call, site.module)
    if _no_supplied_connection(site):
        holds.append("no-supplied-connection")
    if _sole_caller_gated(site, population):
        holds.append("gated-by-sole-caller")
    return holds


def classify(site, population=None):
    holds = shapes_holding(site, population)
    return holds[0] if holds else NO_SHAPE


def attached_pack_uri(site):
    """The call's `uri_params` argument (keyword, or the second positional) is a string
    constant naming `immutable=1`: the pack-database form. It does not prove the first
    argument is a pack path, which is the reason string's claim."""
    call = site.call
    arg = next((k.value for k in call.keywords if k.arg == "uri_params"), None)
    if arg is None and len(call.args) > 1:
        arg = call.args[1]
    return isinstance(arg, ast.Constant) and isinstance(arg.value, str) and "immutable=1" in arg.value.split("&")


def owner_down_branch(site):
    """The call is in the BODY (not the else) of an `if state == "down":` of its own function. It
    reads the branch, not how `state` was set: that "down" means nothing is listening is the
    reason string's claim."""
    child = site.call
    for cur in _ancestors(site.call, site.module):
        if isinstance(cur, _FUNCS):
            return False
        if isinstance(cur, ast.If) and child in cur.body:
            test = cur.test
            if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "state"
                    and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                    and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == "down"):
                return True
        child = cur
    return False


def tracked_py_files():
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", SRC_ROOT],
            cwd=REPO, capture_output=True, check=True, text=True,
        ).stdout
        files = [f for f in out.split("\0") if f.endswith(".py")]
    except (OSError, subprocess.CalledProcessError):
        files = []
    if not files:  # no git metadata: walk the tree
        files = [p.relative_to(REPO).as_posix() for p in (REPO / SRC_ROOT).rglob("*.py")]
    return sorted(files)


# ============================================================ the named table

H = "src/engram/hooks/claude/"

_TRIP = H + "engram-lesson-tripwire-hook.py"
_START = H + "engram-session-start-hook.py"
_SURF = H + "engram-surface-hook.py"
_IFX, _IFE, _ERG, _NSC, _SOLE = SHAPES

class Entry(NamedTuple):
    shape: str
    reason: str = ""  # required for `special`
    # for a special: the structural fact the scanner must still read off the site's AST
    special_shape: str = ""


# key (path, qualname, ordinal) -> Entry
NAMED_SITES = {
    # the caller supplies a connection (the owner shim when its flag is ON); this open is
    # the no-connection branch
    (H + "_hooklib.py", "_focused_ids", 1): Entry(_NSC),
    # lesson-tripwire hook
    (_TRIP, "load_tripwires", 1): Entry(_IFX),
    (_TRIP, "render_triggered_principles", 1): Entry(_IFE),
    (_TRIP, "load_prevention_lessons", 1): Entry(_IFX),
    (_TRIP, "check_in_turn_recall", 1): Entry(_IFX),
    # session-start hook
    (_START, "_check_backup_staleness", 1): Entry(_IFX),
    (_START, "_check_embedding_restore_flag", 1): Entry(_IFX),
    (_START, "focus_block", 1): Entry(_IFX),
    (_START, "saved_focus_sets_block", 1): Entry(_IFX),
    (_START, "session_checkpoint_block", 1): Entry(_IFX),
    (_START, "sleep_status_block", 1): Entry(_IFX),
    (_START, "sleep_status_block", 2): Entry(_IFX),
    (_START, "_main_impl", 1): Entry(
        SPECIAL,
        "the flag-OFF calibration branch opens the store read-only only to test user_version > 0, "
        "so a flag-OFF fire never builds a store (#3741); a deliberate guard, not a data read",
        _IFE,
    ),
    # stop hook
    (H + "engram-stop-hook.py", "_maturity_muted", 1): Entry(_ERG),
    # surface hook
    (_SURF, "_check_db_liveness", 1): Entry(
        SPECIAL,
        "the liveness probe runs only after the owner block has returned on every path; "
        "authorizer-governed (the connection reads PRAGMA user_version and nothing else)",
        _ERG,
    ),
    (_SURF, "_check_embedding_restore_flag", 1): Entry(_IFX),
    (_SURF, "_dormant_focus_set_candidates", 1): Entry(_IFX),
    (_SURF, "_render_triggered_principles_section", 1): Entry(_IFX),
    (_SURF, "_query_attached_packs", 1): Entry(
        SPECIAL,
        "opens an attached pack database (uri_params mode=ro&immutable=1), not the store; "
        "declared out of scope in the ledger registry",
        ATTACHED_PACK_URI,
    ),
    (_SURF, "_main_impl", 1): Entry(_IFX),
    # session-start probe (#5318)
    (H + "_session_probe.py", "_store_version", 1): Entry(
        SPECIAL,
        "reads PRAGMA user_version / table_list only, and only when the probe concludes the owner is "
        "down: a store behind the installed tree has to be reported then, so no reader's flag gates it",
        OWNER_DOWN_BRANCH,
    ),
    # user-identity hook: the gate is in the function's only caller
    (H + "engram-user-identity-hook.py", "get_person_nodes", 1): Entry(_SOLE),
}


# ============================================================================ the real tree


@functools.lru_cache(maxsize=1)
def real_scan():
    """(population, sites, definitions) generated from the shipped source."""
    sources = {}
    for rel in tracked_py_files():
        sources[rel] = (REPO / rel).read_text(encoding="utf-8")
    population = Population.from_sources(sources)
    sites = []
    definitions = []
    for module in population.modules:
        sites.extend(find_sites(sources[module.path], module.path))
        definitions.extend(find_definitions(sources[module.path], module.path))
    return population, sites, definitions


def _describe(site):
    return f"{site.key[0]}:{site.call.lineno} {site.qualname} #{site.key[2]}"


def test_instrument_guard_the_opener_is_defined_exactly_once_in_hooklib():
    """If the opener is renamed or moved the scan would find zero sites and pass; this
    cell goes red instead."""
    _, sites, definitions = real_scan()
    assert definitions == [OPENER_DEF_PATH], (
        f"`def {OPENER}` must be found exactly once, in {OPENER_DEF_PATH}; found in {definitions}. "
        "The row-33 call-site scan is keyed on this name: update it, do not let it pass on zero sites."
    )
    assert sites, f"the scan found no `{OPENER}` call site at all: the instrument is blind"


def test_generated_call_site_keys_equal_the_named_table():
    _, sites, _ = real_scan()
    generated = {s.key for s in sites}
    assert len(generated) == len(sites), "two sites share one key (ordinals must be unique per function)"
    unnamed = sorted(generated - set(NAMED_SITES))
    stale = sorted(set(NAMED_SITES) - generated)
    where = {s.key: _describe(s) for s in sites}
    assert not unnamed and not stale, (
        f"{len(sites)} live-store call sites generated, {len(NAMED_SITES)} named. "
        f"UNNAMED (a new call site: put it in a flag-OFF shape or name it a special): "
        f"{[where[k] for k in unnamed]}. STALE (named but not in the source): {stale}"
    )


def test_each_named_shape_actually_holds_for_its_site():
    population, sites, _ = real_scan()
    bad = []
    for s in sites:
        entry = NAMED_SITES.get(s.key)
        if entry is None:
            continue  # reported by the key-set cell
        shape = entry.shape
        if shape == SPECIAL:
            continue
        holds = shapes_holding(s, population)
        if shape not in holds:
            bad.append(f"{_describe(s)}: table says {shape!r}, the AST gives {holds or NO_SHAPE}")
    assert not bad, f"named shape does not hold: {bad}"


def test_table_uses_only_the_closed_shape_set_and_every_special_has_a_reason():
    assert NAMED_SITES, "the named table is empty"
    for key, entry in NAMED_SITES.items():
        shape, reason = entry.shape, entry.reason
        assert shape in CLOSED_SHAPES, f"{key}: {shape!r} is not in the closed shape set {CLOSED_SHAPES}"
        if shape == SPECIAL:
            assert isinstance(reason, str) and reason.strip(), f"{key}: a special needs a reason string"
            assert entry.special_shape in SPECIAL_CHECKS, f"{key}: special_shape {entry.special_shape!r} not in {SPECIAL_CHECKS}"
        else:
            assert not entry.special_shape, f"{key}: only a special carries a special_shape"


def test_exactly_the_four_named_specials():
    specials = sorted((k[0], k[1], e.special_shape) for k, e in NAMED_SITES.items() if e.shape == SPECIAL)
    assert specials == [
        (H + "_session_probe.py", "_store_version", OWNER_DOWN_BRANCH),
        (H + "engram-session-start-hook.py", "_main_impl", "if-else-branch"),
        (H + "engram-surface-hook.py", "_check_db_liveness", "early-return-guard"),
        (H + "engram-surface-hook.py", "_query_attached_packs", ATTACHED_PACK_URI),
    ], specials


def test_each_special_still_holds_the_structure_recorded_for_it():
    """A special is named, but not exempt: its flag-OFF shape (or the attached-pack opener
    argument) is still read off the site's AST, so a gate edited away turns this red."""
    population, sites, _ = real_scan()
    bad = []
    for s in sites:
        entry = NAMED_SITES.get(s.key)
        if entry is None or entry.shape != SPECIAL:
            continue
        if entry.special_shape == ATTACHED_PACK_URI:
            ok, saw = attached_pack_uri(s), "no immutable=1 uri_params argument"
        elif entry.special_shape == OWNER_DOWN_BRANCH:
            ok, saw = owner_down_branch(s), 'not in the body of `if state == "down":`'
        else:
            holds = shapes_holding(s, population)
            ok, saw = entry.special_shape in holds, holds or NO_SHAPE
        if not ok:
            bad.append(f"{_describe(s)}: recorded {entry.special_shape!r}, the AST gives {saw}")
    assert not bad, f"a special no longer holds its recorded structure: {bad}"


def test_the_user_identity_read_is_recognised_through_its_sole_caller():
    population, sites, _ = real_scan()
    (site,) = [s for s in sites if s.key[0].endswith("engram-user-identity-hook.py")]
    assert shapes_holding(site, population) == ["gated-by-sole-caller"]


# ============================================================ synthetic controls


def _sites(source, path="m.py", extra=None):
    """(sites, population) for a synthetic module (plus optional other modules)."""
    mapping = {path: textwrap.dedent(source)}
    for p, src in (extra or {}).items():
        mapping[p] = textwrap.dedent(src)
    population = Population.from_sources(mapping)
    return find_sites(mapping[path], path), population


def _one(source, path="m.py", extra=None):
    sites, population = _sites(source, path, extra)
    assert len(sites) == 1, [(s.qualname, s.ordinal) for s in sites]
    return sites[0], population


def _classes(source, **kw):
    sites, population = _sites(source, **kw)
    return [classify(s, population) for s in sites]


def test_ungated_call_is_no_shape():
    assert _classes("""
        def f(p):
            conn = connect_regular_ro(p)
            return conn
    """) == [NO_SHAPE]


def test_the_word_owner_elsewhere_in_the_function_does_not_gate_the_call():
    # a scanner that looks for the substring 'owner' anywhere in the function would pass this
    assert _classes("""
        def f(p):
            owner = _owner_active()
            note = "owner"
            owner_conn = None
            conn = connect_regular_ro(p)
            return conn, owner_conn, note
    """) == [NO_SHAPE]


def test_a_non_gate_test_is_not_a_gate():
    assert _classes("""
        def f(p, enabled):
            conn = a() if enabled else connect_regular_ro(p)
            if enabled:
                pass
            else:
                c2 = connect_regular_ro(p)
            return conn
    """) == [NO_SHAPE, NO_SHAPE]


def test_shape_ifexp_orelse():
    assert _classes("""
        def f(p):
            owner = _owner_active()
            return _owner_conn() if owner else connect_regular_ro(p, timeout=1.0)
    """) == ["ifexp-orelse"]


def test_shape_ifexp_orelse_with_a_gate_helper_call():
    assert _classes("""
        def f(p):
            return _owner_conn() if _owner_active() else connect_regular_ro(p)
    """) == ["ifexp-orelse"]


def test_shape_if_else_branch():
    assert _classes("""
        def f(p):
            owner = _owner_active()
            if owner:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn
    """) == ["if-else-branch"]


def test_shape_if_else_branch_when_nested_below_the_else():
    assert _classes("""
        def f(p):
            owner = _owner_active()
            if owner:
                conn = _owner_conn()
            else:
                try:
                    conn = connect_regular_ro(p)
                except Exception:
                    conn = None
            return conn
    """) == ["if-else-branch"]


def test_shape_early_return_guard_with_the_stop_hook_try_except_body():
    # shaped like the stop hook's guard: the body is a try whose every path returns or raises
    assert _classes("""
        def muted(path):
            try:
                if _owner_reads_enabled():
                    try:
                        return via_owner()
                    except Failure:
                        raise
                    except Exception as exc:
                        raise Failure(str(exc)) from None
                conn = connect_regular_ro(path)
                return conn.execute("x")
            except Exception:
                return False
    """) == ["early-return-guard"]


def test_early_return_guard_needs_every_path_to_exit():
    # one handler falls through: the flag-ON fire can reach the direct open
    assert _classes("""
        def muted(path):
            if _owner_reads_enabled():
                try:
                    return via_owner()
                except Exception:
                    pass
            conn = connect_regular_ro(path)
            return conn
    """) == [NO_SHAPE]


def test_early_return_guard_if_else_and_with_and_finally_forms():
    assert _classes("""
        def a(p):
            if _owner_active():
                if x():
                    return 1
                else:
                    raise Err()
            return connect_regular_ro(p)

        def b(p):
            if _owner_active():
                with lock():
                    return 1
            return connect_regular_ro(p)

        def c(p):
            if _owner_active():
                try:
                    note()
                finally:
                    return 1
            return connect_regular_ro(p)
    """) == ["early-return-guard"] * 3


def test_early_return_guard_if_without_else_does_not_always_exit():
    assert _classes("""
        def a(p):
            if _owner_active():
                if x():
                    return 1
            return connect_regular_ro(p)
    """) == [NO_SHAPE]


def test_early_return_guard_must_come_before_the_call():
    assert _classes("""
        def a(p):
            conn = connect_regular_ro(p)
            if _owner_active():
                return 1
            return conn
    """) == [NO_SHAPE]


def test_early_return_guard_on_a_negated_gate_is_the_wrong_polarity():
    # `if not owner: return` leaves only the flag-ON path after it
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if not owner:
                return 1
            return connect_regular_ro(p)
    """) == [NO_SHAPE]


def test_shape_no_supplied_connection():
    assert _classes("""
        def ids(read_conn=None):
            owned = read_conn is None
            if owned:
                conn = connect_regular_ro("p", timeout=0.2)
            else:
                conn = read_conn
            return conn
    """) == ["no-supplied-connection"]


def test_no_supplied_connection_needs_the_name_bound_to_a_parameter_none_test():
    assert _classes("""
        def ids(read_conn=None):
            owned = other is None
            if owned:
                conn = connect_regular_ro("p")
            return conn

        def ids2(read_conn=None):
            if read_conn:
                conn = connect_regular_ro("p")
            return conn

        def ids3(read_conn=None):
            no_conn = read_conn is None
            if not no_conn:
                conn = connect_regular_ro("p")
            return conn
    """) == [NO_SHAPE] * 3


def test_call_in_the_flag_on_branch_is_not_recognised():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            return connect_regular_ro(p) if owner else _owner_conn()

        def b(p):
            owner = _owner_active()
            if owner:
                return connect_regular_ro(p)
            return None
    """) == [NO_SHAPE, NO_SHAPE]


def test_call_inside_the_gate_test_itself_is_not_recognised():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if owner or connect_regular_ro(p):
                return 1
            return 2
    """) == [NO_SHAPE]


def test_negated_gate_call_in_its_body_is_recognised():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if not owner:
                conn = connect_regular_ro(p)
            else:
                conn = _owner_conn()
            return conn

        def b(p):
            owner = _owner_active()
            return connect_regular_ro(p) if not owner else _owner_conn()
    """) == ["if-else-branch", "ifexp-orelse"]


def test_negated_gate_call_in_its_else_is_not_recognised():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if not owner:
                conn = None
            else:
                conn = connect_regular_ro(p)
            return conn

        def b(p):
            owner = _owner_active()
            return _owner_conn() if not owner else connect_regular_ro(p)
    """) == [NO_SHAPE, NO_SHAPE]


def test_double_negation_flips_back_and_compound_tests_are_not_gates():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if not not owner:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn

        def b(p, x):
            owner = _owner_active()
            if owner and x:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn

        def c(p):
            owner = _owner_active()
            if owner is None:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn
    """) == ["if-else-branch", NO_SHAPE, NO_SHAPE]


def test_alias_import_call_is_found():
    sites, _ = _sites("""
        from _hooklib import connect_regular_ro as open_ro

        def f(p):
            return open_ro(p)
    """)
    assert [(s.qualname, s.ordinal) for s in sites] == [("f", 1)]


def test_attribute_call_is_found():
    sites, _ = _sites("""
        import _hooklib

        def f(p):
            return _hooklib.connect_regular_ro(p)
    """)
    assert [(s.qualname, s.ordinal) for s in sites] == [("f", 1)]


def test_the_opener_definition_is_not_a_site_and_is_counted_once():
    src = textwrap.dedent("""
        def connect_regular_ro(path):
            return path

        def other():
            return 1
    """)
    assert find_sites(src, "m.py") == []
    assert find_definitions(src, "m.py") == ["m.py"]


def test_unrelated_name_is_not_a_site():
    sites, _ = _sites("""
        def f(p):
            return connect_regular_ro_extra(p) + other.connect_ro(p)
    """)
    assert sites == []


def test_keys_carry_the_qualified_name_and_a_one_based_ordinal_in_source_order():
    sites, _ = _sites("""
        class K:
            def m(self, p):
                a = connect_regular_ro(p)
                b = connect_regular_ro(p)

        def outer(p):
            def inner():
                return connect_regular_ro(p)
            return inner

        x = connect_regular_ro("p")
    """)
    assert [s.key for s in sites] == [
        ("m.py", "K.m", 1),
        ("m.py", "K.m", 2),
        ("m.py", "outer.inner", 1),
        ("m.py", "<module>", 1),
    ]


# ---- gated-by-sole-caller ----

_VI_GATED = """
    def get_nodes():
        conn = connect_regular_ro(DB)
        return conn

    def main():
        if _owner_reads_enabled():
            people = via_owner()
        else:
            people = get_nodes()
        return people
"""


def test_sole_caller_gated_in_its_else_is_recognised():
    assert _classes(_VI_GATED) == ["gated-by-sole-caller"]


def test_sole_caller_gated_by_an_ifexp_or_a_guard_is_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            owner = _owner_active()
            return via_owner() if owner else get_nodes()
    """) == ["gated-by-sole-caller"]
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            if _owner_active():
                return via_owner()
            return get_nodes()
    """) == ["gated-by-sole-caller"]


def test_sole_caller_two_callers_is_not_recognised():
    assert _classes(_VI_GATED + """
    def other():
        owner = _owner_active()
        return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE]


def test_sole_caller_ungated_is_not_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            return get_nodes()
    """) == [NO_SHAPE]


def test_sole_caller_function_passed_as_a_callback_or_bare_name_is_not_recognised():
    assert _classes(_VI_GATED + """
    CALLBACKS = [get_nodes]
    """) == [NO_SHAPE]
    assert _classes(_VI_GATED + """
    def reg():
        register(get_nodes)
    """) == [NO_SHAPE]
    assert _classes(_VI_GATED + """
    def attr(mod):
        return mod.get_nodes
    """) == [NO_SHAPE]


def test_sole_caller_in_the_flag_on_branch_is_not_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            if _owner_reads_enabled():
                people = get_nodes()
            else:
                people = via_owner()
            return people
    """) == [NO_SHAPE]


def test_sole_caller_gate_must_be_in_the_callers_own_function_no_chains():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def helper():
            return get_nodes()

        def main():
            owner = _owner_active()
            return via_owner() if owner else helper()
    """) == [NO_SHAPE]


def test_sole_caller_at_module_level_has_no_function_to_gate_in():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        people = get_nodes()
    """) == [NO_SHAPE]


def test_sole_caller_shape_needs_a_module_level_function():
    assert _classes("""
        class K:
            def get_nodes(self):
                return connect_regular_ro(DB)

        def main(k):
            owner = _owner_active()
            return via_owner() if owner else k.get_nodes()
    """) == [NO_SHAPE]


def test_sole_caller_another_unguarded_opener_path_inside_the_function_breaks_it():
    assert _classes("""
        def get_nodes():
            a = connect_regular_ro(DB)
            b = connect_regular_ro(DB)
            return a, b

        def main():
            owner = _owner_active()
            return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE, NO_SHAPE]
    assert _classes("""
        def get_nodes():
            keep = connect_regular_ro
            return connect_regular_ro(DB)

        def main():
            owner = _owner_active()
            return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE]


def test_sole_caller_reference_is_counted_across_the_whole_population():
    other = """
        from m import get_nodes

        def elsewhere():
            return get_nodes
    """
    assert _classes(_VI_GATED, extra={"n.py": other}) == [NO_SHAPE]
    attr = """
        import m

        def elsewhere():
            return m.get_nodes()
    """
    assert _classes(_VI_GATED, extra={"n.py": attr}) == [NO_SHAPE]


def test_sole_caller_a_string_naming_the_function_is_not_a_reference():
    assert _classes(_VI_GATED + """
    REGISTRY = {"sites": ["m.py:get_nodes"]}
    """) == ["gated-by-sole-caller"]


def test_sole_caller_may_live_in_another_file():
    caller = """
        def main():
            if _owner_reads_enabled():
                return 1
            return get_nodes()
    """
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)
    """, extra={"n.py": caller}) == ["gated-by-sole-caller"]


# ---- the owner-gate rule: an explicit helper set, or a local assigned from one ----


def test_a_helper_outside_the_explicit_set_is_not_a_gate_even_with_owner_in_its_name():
    assert _classes("""
        def f(p):
            return a() if _owner_read_failed() else connect_regular_ro(p)

        def g(p):
            if _owner_read_failed():
                c = a()
            else:
                c = connect_regular_ro(p)
            return c
    """) == [NO_SHAPE, NO_SHAPE]


def test_a_variable_named_for_owner_is_not_a_gate_unless_assigned_from_a_gate_helper():
    assert _classes("""
        def a(p):
            owner_failed = _owner_failed()
            return x() if owner_failed else connect_regular_ro(p)

        def b(p, owner_failed):
            return x() if owner_failed else connect_regular_ro(p)

        def c(p):
            owner = compute()
            return x() if owner else connect_regular_ro(p)

        def d(p, owner):
            return x() if owner else connect_regular_ro(p)

        def e(p):
            owner = _owner_active()
            owner = compute()
            return x() if owner else connect_regular_ro(p)
    """) == [NO_SHAPE] * 5


def test_a_local_assigned_from_a_gate_helper_is_a_gate_with_its_polarity():
    assert _classes("""
        def a(p):
            owner = _owner_active()
            if not owner:
                c = connect_regular_ro(p)
            else:
                c = x()
            return c

        def b(p):
            owner = _owner_reads_enabled()
            return x() if owner else connect_regular_ro(p)

        def c(p):
            owner = _owner_active()
            if not owner:
                c = x()
            else:
                c = connect_regular_ro(p)
            return c
    """) == ["if-else-branch", "ifexp-orelse", NO_SHAPE]


def test_the_local_must_be_assigned_in_the_same_function():
    assert _classes("""
        def setup():
            owner = _owner_active()

        def f(p):
            return x() if owner else connect_regular_ro(p)
    """) == [NO_SHAPE]


def test_a_gate_helper_named_but_not_called_is_not_a_gate():
    assert _classes("""
        def f(p):
            return x() if _owner_active else connect_regular_ro(p)
    """) == [NO_SHAPE]


def test_a_gate_helper_called_through_an_attribute_is_a_gate():
    assert _classes("""
        def f(p):
            return x() if hooklib._owner_active() else connect_regular_ro(p)
    """) == ["ifexp-orelse"]


def test_a_name_containing_owned_is_not_a_gate():
    assert _classes("""
        def ids(read_conn=None):
            owned = read_conn is None
            if owned:
                conn = x()
            else:
                conn = connect_regular_ro("p")
            return conn
    """) == [NO_SHAPE]


def test_sole_caller_whose_gate_is_not_a_gate_helper_is_not_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            if _owner_read_failed():
                people = via_owner()
            else:
                people = get_nodes()
            return people
    """) == [NO_SHAPE]


def test_a_constant_false_guard_is_not_a_gate():
    assert _classes("""
        def liveness(p):
            if False:
                return 1
            return connect_regular_ro(p)
    """) == [NO_SHAPE]
    assert _classes("""
        def liveness(p):
            if _owner_active():
                return 1
            return connect_regular_ro(p)
    """) == ["early-return-guard"]


@pytest.mark.parametrize("body,expected", [
    ('if state == "up":\n        pass\n    elif state == "down":\n        connect_regular_ro(p)', True),
    ('if state == "down":\n        pass\n    else:\n        connect_regular_ro(p)', False),
    ('if state != "down":\n        connect_regular_ro(p)', False),
    ('if state == "up":\n        connect_regular_ro(p)', False),
    ('connect_regular_ro(p)', False),
    ('if state == "down":\n        def g():\n            connect_regular_ro(p)', False),
])
def test_owner_down_branch_reads_the_enclosing_test(body, expected):
    sites, _ = _sites("def f(state, p):\n    " + body + "\n")
    assert [owner_down_branch(s) for s in sites] == [expected]


def test_attached_pack_uri_reads_the_opener_argument():
    def one(call):
        sites, _ = _sites(f"def f(p, uri):\n    return {call}\n")
        return attached_pack_uri(sites[0])

    assert one('connect_regular_ro(p, uri_params="mode=ro&immutable=1")')
    assert one('_hooklib.connect_regular_ro(p, "mode=ro&immutable=1")')
    assert not one("connect_regular_ro(p)")
    assert not one('connect_regular_ro(p, uri_params="mode=ro")')
    assert not one("connect_regular_ro(p, uri_params=uri)")
    assert not one('connect_regular_ro(p, timeout="immutable=1")')
