#!/usr/bin/env python3
"""tools/engramd_read_scan.py -- build-time read-template scanner (U4c, #3196,
part of #2652; design docs/internal/2652-security-slice-design.md SS3.2-3.5).

Walks the call graph from declared hook roots and classifies every
``.execute*`` call it reaches. The output is the committed template list
``src/engram/engramd_read_templates.json`` that the owner's read-template
registry (src/engram/engramd_read_registry.py) loads at start.

THIS IS A BUILD-TIME TOOL. It reads Python source and reports; it never
modifies the tree it scans.

Reuse (R11)
===========
The call graph, the root resolution (``<file>:<function>`` and the
self-rooted ``<file>:<line>`` form) and the breadth-first reach all come
from ``tools/write_op_census.py`` (U2): ``_scan_package`` builds the graph,
``_resolve_root`` resolves a declared root, ``_bfs_reach`` walks it. U2's
own site detector only sees write verbs, so a READ-site classifier lives
here, alongside, and feeds ``_bfs_reach`` its own per-function site lists.
U2's behaviour is not touched.

Outcome per reached site (R10)
==============================
  literal / module_literal SELECT (also WITH, VALUES) -> a registered template
  PRAGMA <name>  (bare)                                -> authorizer_governed
  INSERT/UPDATE/DELETE/REPLACE/DDL/transaction verbs,
    and any PRAGMA with ``=`` or an argument list      -> write_sites
  a site named by an ``exclusions`` entry              -> declared_out_of_scope
    (a function-form entry also pins the EXACT number of execute sites in
    that function; a different number is ``exclusion_site_count_mismatch``)
  EVERYTHING ELSE -- an f-string, a variable, a concatenation, a call, a
  statement whose verb is not recognised, a PRAGMA in argument form -- and
  an exclusion that names no reached site             -> ``failures``

Any failure makes the CLI exit 1 and write NOTHING. There is no allow-list,
no "pending" bucket, no ignore default: an unknown kind is a failure.

Known holes, stated rather than hidden
======================================
* The root set is PRESCRIBED, not checked (same hole (b) as U2): a hook
  function or module-level site left out of the config is not scanned.
* U2's edges match calls by bare name across the package (a name collision
  over-reaches) and attribute calls (``obj.method()``) produce no edge (an
  unseen call under-reaches). Neither effect has been measured as dominant.
* A literal reached through a function-local variable is a ``variable``
  failure, not a template: only a call-site literal, an adjacent-literal
  concatenation, or a single module-level string constant is readable.
* The scanner classifies nothing against a schema; the registry does that at
  load time against the LIVE store (R12).

CLI
===
    python tools/engramd_read_scan.py --package DIR --config FILE --out FILE
    python tools/engramd_read_scan.py --package DIR --config FILE --check FILE

config: {"roots": ["<file>:<function>" | "<file>:<line>", ...],
         "exclusions": [{"site": "<file>:<function-qualname>", "sites": N >= 1,
                         "reason": "..."} |
                        {"site": "<file>:<line>", "reason": "..."}],
         "write_holders": ["<file>:<function>", ...],        # optional, default []
         "expected_write_sites": ["<file>:<function-qualname>", ...],  # REQUIRED by the CLI
         "ro_connect_openers": [{"site": "<file>:<function-qualname>",
                                 "reason": "...", "connects": N}, ...]}  # optional, default []

Write holders and the expected set (#3861)
==========================================
``write_sites`` is the machine inventory of functions that write the store
DIRECTLY, on a connection they opened themselves. Finding write SQL textually
per reached function misses a write whose SQL moved behind an import, so:

* ``write_holders``: functions that execute a write on a connection their CALLER
  passes in (initially ``engram_moment_cursor.py:advance_moment_cursor``). A
  reached function that CALLS a registered holder is a write site, counted once,
  wherever the SQL text lives. The call is resolved through the AST, so
  ``from M import f as g`` then ``g(...)``, ``import M [as N]`` then ``N.f(...)``
  and ``from P import M`` then ``M.f(...)`` all count; the module is matched by
  its file stem. Holders say nothing about reads (those still need literal SQL)
  and the holder's own composed SQL is not parsed. A holder naming no function
  in the package is a config error (exit 2).
* ``expected_write_sites``: a hand-maintained, EXACT set (nothing in the repo
  writes the config). The scan fails when the fresh ``write_sites`` differs, with
  kind ``write_site_missing`` (a site left the scan) or ``write_site_extra`` (a
  new direct write site), each carrying a ``message``. The CLI REQUIRES the key
  (exit 2 if absent: a missing key must not turn the check off); the Python
  ``scan()`` parameter may be None for unit-level calls (no comparison).
* an unclassified read-write connect: a reached function that opens a WRITABLE
  ``sqlite3.connect`` (no ``mode=ro`` in its arguments) and has no execute site of
  any kind, no holder call and no exclusion fails as kind ``unclassified``. A
  plain read of a non-``mode=ro`` connect that HAS a registered template is fine.
  ``ro_connect_openers`` lists functions whose every connect is read-only because
  the URI is built read-only elsewhere (``{"site", "reason", "connects"}``); an entry
  whose ``connects`` differs from the function's ``sqlite3.connect`` count (so also one
  naming no function, or a function with none) is a config error (exit 2).
  A connect counts as read-only only when the database argument ends in literal text that passes the
  same rule ``_hooklib.connect_regular_ro`` enforces (``_query_is_read_only``).
  Limits: a read-write connection opened inside a helper and returned to the
  function is not seen; holder calls are resolved for ``from m import f [as g]``,
  ``import m [as n]; n.f()`` and ``from p import m; m.f()``, not for a dotted
  ``import a.b; a.b.f()`` chain; and only functions reachable from the roots are
  scanned.
  A connect counts as read-only only if the LEFTMOST literal text of the database argument starts with the exact
  lower-case text ``file:`` (#5268): SQLite applies URI parameters only to a name that starts with ``file:``, and a
  plain name ending in a literal ``?mode=ro`` opens read-write even with ``uri=True``. A head that is not a literal
  (a name, a call, a ternary, an f-string that starts with a computed part) proves nothing and is not read-only.
  That includes a head built by a call that always yields a ``file:`` URI (a path object's ``as_uri()`` call):
  the scan cannot see what it returns, so a connect spelled that way is not counted read-only and needs an
  ``ro_connect_openers`` entry if a scanned function uses it.
  A computed part BETWEEN a literal ``file:`` and a literal ``?mode=ro`` (for example an f-string whose path comes
  from a name) counts as read-only to the scan; it changes the mode only if it carries its own '?' or '#', and
  keeping that out is the path-quoting rule of #4171, applied where the path is built (``connect_regular_ro``
  percent-quotes the path). The scan cannot see run-time values, so this stays a documented limit, and requiring
  the path part to be a single name would only move the computed text into a variable, which the scan reads the
  same way.

Site identity in the committed file (#3342)
===========================================
Every site written to the committed file (``templates[].sites``,
``write_sites``, ``authorizer_governed``, ``declared_out_of_scope``) is keyed
``<file>:<function-qualname>`` (``Class.method``, ``outer.inner``; ``<module>``
for a module-level execute), NOT ``<file>:<line>``, so an edit that merely
shifts line numbers cannot redden the drift gate. A function holding N sites of
one template lists its ``file:function`` N times, so a site added or removed
inside one function still changes the file. An exclusion in the function form
covers every site of that function but MUST carry ``"sites": N`` (an int >= 1),
the exact number of execute sites (any kind, classifiable or not) it covers. If
the function holds a different number -- a read added, or one removed -- the scan
fails with ``exclusion_site_count_mismatch``, so a new read in an excluded
function turns the gate red instead of being silently suppressed (#3345). A
function-form entry without a valid ``sites`` is a config error (exit 2). The
line form is still accepted and needs no count. The count is a config-side pin;
it is not serialised into the committed file.
Failures (never committed) keep ``file:line`` for diagnostics.

Exit 0 ok; 1 failures (or ``--check`` drift/missing file); 2 bad input
(missing package dir, unreadable or malformed config, unresolvable root).
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

SCHEMA_VERSION = 1
MODULE_FUNC = "<module>"  # func part of the key for a module-level execute site


def _load_u2():
    """Load tools/write_op_census.py (U2) from beside this file."""
    existing = sys.modules.get("write_op_census")
    if existing is not None and hasattr(existing, "_scan_package"):
        return existing
    path = Path(__file__).resolve().with_name("write_op_census.py")
    spec = importlib.util.spec_from_file_location("write_op_census", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["write_op_census"] = mod  # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return mod


@dataclasses.dataclass(frozen=True)
class ReadSite:
    """One ``.execute*`` call. ``file``/``line``/``col_offset`` are the three
    attributes U2's ``_bfs_reach`` keys on."""

    file: str
    line: int
    col_offset: int
    kind: str  # literal | module_literal | fstring | variable | concat | call | executescript
    sql: Optional[str]
    func: str = MODULE_FUNC  # dotted qualname of the enclosing def/class chain

    @property
    def id(self) -> str:
        """Line-keyed id: used for failure diagnostics and (still accepted)
        line-form exclusions. NEVER written into the committed file."""
        return f"{self.file}:{self.line}"

    @property
    def key(self) -> str:
        """``<file>:<function-qualname>`` -- the drift-stable identity written
        into the committed file (#3342): a line shift cannot change it."""
        return f"{self.file}:{self.func}"


# ---------------------------------------------------------------------------
# Site extraction
# ---------------------------------------------------------------------------


def _module_string_constants(tree: ast.Module) -> Dict[str, Optional[str]]:
    """Module-level ``NAME = "literal"`` assignments. A name assigned more
    than once at module level maps to None (not a single readable constant)."""
    consts: Dict[str, Optional[str]] = {}
    for node in tree.body:
        targets: List[ast.expr] = []
        value = None
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        for tgt in targets:
            if not isinstance(tgt, ast.Name):
                continue
            readable = isinstance(value, ast.Constant) and isinstance(value.value, str)
            if tgt.id in consts:
                consts[tgt.id] = None
            else:
                consts[tgt.id] = value.value if readable else None
    return consts


def _bound_names(func: ast.AST) -> Set[str]:
    """Every name bound anywhere in ``func`` (parameters, plain / augmented /
    annotated assignment, ``for`` and ``with ... as`` targets, walrus,
    comprehension targets -- all are ``Name`` nodes in Store context -- plus
    ``except ... as``, imports and nested def/class names). Deliberately
    over-inclusive (nested scopes are walked too): the only cost of a name
    wrongly counted as bound is a ``variable`` failure, which fails closed."""
    bound: Set[str] = set()
    args = getattr(func, "args", None)
    if args is not None:
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if a is not None:
                bound.add(a.arg)
    for node in ast.walk(func):
        if isinstance(node, ast.arg):  # params of ANY lambda / nested function
            bound.add(node.arg)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not func:
            bound.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
    return bound


def _classify_arg(
    call: ast.Call, consts: Dict[str, Optional[str]], shadowed: Set[str] = frozenset()
) -> Tuple[str, Optional[str]]:
    if not call.args or isinstance(call.args[0], ast.Starred):
        return "variable", None
    arg = call.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return "literal", arg.value
    if isinstance(arg, ast.Name):
        if arg.id in shadowed:
            # Bound in the enclosing function (or one lexically around it):
            # the module constant of the same name is NOT what runs.
            return "variable", None
        value = consts.get(arg.id)
        if value is not None:
            return "module_literal", value
        return "variable", None
    if isinstance(arg, ast.JoinedStr):
        return "fstring", None
    if isinstance(arg, ast.BinOp):
        return "concat", None
    if isinstance(arg, ast.Call):
        return "call", None
    return "variable", None


def _execute_sites(
    node: ast.AST, relfile: str, consts, u2, shadowed: Set[str] = frozenset(), func: str = MODULE_FUNC
) -> List[ReadSite]:
    """Every ``.execute*`` call in ``node``'s direct body (U2's own
    ``_direct_body_nodes``: nested defs are scanned as their own entries)."""
    sites: List[ReadSite] = []
    for child in u2._direct_body_nodes(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr.startswith("execute")
        ):
            if child.func.attr == "executescript":
                # Runs many statements: never classifiable by a first verb.
                sites.append(ReadSite(relfile, child.lineno, child.col_offset, "executescript", None, func))
                continue
            kind, sql = _classify_arg(child, consts, shadowed)
            sites.append(ReadSite(relfile, child.lineno, child.col_offset, kind, sql, func))
    return sites


_MISSING_MSG = ("a direct write site left the scan. If it was retired to the owner, delete it from "
                "expected_write_sites in this PR. If its SQL moved, register the holder.")
_EXTRA_MSG = "a new direct write site. Add it to expected_write_sites and the ledger."


@dataclasses.dataclass
class _FuncFacts:
    key: str  # ``<file>:<qualname>``, the same identity a ReadSite carries
    calls: Set[Tuple[str, str]]  # resolved (module-file-stem, function-name) pairs
    rw_connect_lines: List[int]  # lines of writable ``sqlite3.connect`` calls
    connect_count: int = 0  # every ``sqlite3.connect`` call, read-only or not


def _file_imports(tree: ast.Module):
    """File-wide import maps (over-inclusive: every import statement anywhere in the file).
    -> (from_names, mod_names, sqlite_mods, connect_names):
      from_names: local -> (module's last dotted part or None, imported name)
      mod_names:  local -> module stem (``import a.b as N`` -> b; ``import M`` -> M)
      sqlite_mods: local names bound to the sqlite3 module
      connect_names: local names bound to ``sqlite3.connect``"""
    from_names: Dict[str, Tuple[Optional[str], str]] = {}
    mod_names: Dict[str, str] = {}
    sqlite_mods: Set[str] = set()
    connect_names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "sqlite3":
                    sqlite_mods.add(a.asname or "sqlite3")
                if a.asname:
                    mod_names[a.asname] = a.name.rpartition(".")[2]
                elif "." not in a.name:
                    mod_names[a.name] = a.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module.rpartition(".")[2] if node.module else None
            for a in node.names:
                local = a.asname or a.name
                from_names[local] = (mod, a.name)
                if node.module == "sqlite3" and a.name == "connect":
                    connect_names.add(local)
    return from_names, mod_names, sqlite_mods, connect_names


_RO_QUERY_CHARS = re.compile(r"[A-Za-z0-9_=&]*")


def _query_is_read_only(text: str) -> bool:
    """The rule ``_hooklib.connect_regular_ro`` enforces at run time, applied to a URI literal:
    the text after the first '?' holds only characters SQLite gives no meaning (no '%', '#',
    '?') and exactly one ``mode`` key whose value is exactly ``ro``."""
    # SQLite ends the URI at '#': a '#' before the '?' drops the whole query (and with it mode=ro),
    # one after it is refused by the character rule below anyway. Measured: 'file:q#frag?mode=ro'
    # opens q read-write.
    if "?" not in text or "#" in text:
        return False
    query = text.split("?", 1)[1]
    if not _RO_QUERY_CHARS.fullmatch(query):
        return False
    modes = [p.partition("=")[2] if "=" in p else None
             for p in query.split("&") if p.partition("=")[0] == "mode"]
    return modes == ["ro"]


def _literal_tail(node: Optional[ast.AST]) -> Optional[str]:
    """The literal text that ENDS the connect's database expression, or None when anything
    computed comes last. A whole string constant; the last piece of an f-string; the right
    operand of a ``+``. A ternary, a call or a name is None: nothing about it is provable."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[-1], ast.Constant):
        return node.values[-1].value
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
            and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
        return node.right.value
    return None


def _literal_head(node: Optional[ast.AST]) -> Optional[str]:
    """The literal text that STARTS the connect's database expression, or None when anything
    computed comes first. A whole string constant; the first piece of an f-string when it is a
    constant; for a ``+`` the head of its left operand (so a chain of additions reads its
    leftmost piece). A ternary, a call or a name is None: nothing about it is provable."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return node.values[0].value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal_head(node.left)
    return None


def _is_read_only_arg(call: ast.Call) -> bool:
    """True only when this connect is PROVABLY read-only: ``uri=True`` is passed as a literal, the
    database argument STARTS with the exact lower-case literal text ``file:``, and it ends in literal
    text whose query passes ``_query_is_read_only``. The head rule (#5268): SQLite applies URI
    parameters only to a name that starts with ``file:``; any other name, even with ``uri=True``, is
    a plain file name and opens read-write (measured on SQLite 3.45.1: a plain name ending in a
    literal read-only query created and wrote a file literally named so; so did an upper-case
    ``FILE:`` scheme). A head that is not a literal is not provable, so it is not read-only.
    ``uri=True`` is required because without it the reading is build-dependent: whether SQLite
    takes a ``file:`` string as a URI depends on how it was compiled (measured: python.org 3.12
    with SQLite 3.49.1 treats it as a file NAME and creates a new writable file; Apple's 3.51.0
    build and a 3.45.1 build apply the query). Universal, not existential: a ``mode=ro`` anywhere
    else in the arguments proves nothing (a ternary, an f-string or a ``+`` with a computed tail
    can be read-write). Limit: a computed value BETWEEN the literal head and the literal query (a path
    formatted into an f-string after a literal ``file:`` and ahead of a literal ``?mode=ro``) is assumed
    not to hold its own '?' or '#'; that is the path-quoting rule (#4171), not checkable here."""
    db = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "database"), None)
    uri_flag = next((k.value for k in call.keywords if k.arg == "uri"), None)
    if not (isinstance(uri_flag, ast.Constant) and uri_flag.value is True):
        return False
    head = _literal_head(db)
    if head is None or not head.startswith("file:"):
        return False
    tail = _literal_tail(db)
    return tail is not None and _query_is_read_only(tail)


def _scan_function_facts(package_dir: Path, u2) -> Dict[tuple, _FuncFacts]:
    """Per function (U2's FuncKey): the calls it makes, resolved through the file's imports,
    and its writable ``sqlite3.connect`` lines. Nested defs are their own entries."""
    facts: Dict[tuple, _FuncFacts] = {}
    for path in sorted(package_dir.rglob("*.py")):
        relfile = u2._relpath(path, package_dir)
        tree = ast.parse(path.read_text(), filename=relfile)
        from_names, mod_names, sqlite_mods, connect_names = _file_imports(tree)
        own_stem = Path(relfile).stem
        parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        for node in ast.walk(tree):
            if not isinstance(node, u2._STOP_TYPES):
                continue
            calls: Set[Tuple[str, str]] = set()
            rw: List[int] = []
            n_connect = 0
            for child in u2._direct_body_nodes(node):
                if not isinstance(child, ast.Call):
                    continue
                fn = child.func
                if isinstance(fn, ast.Name):
                    if fn.id in connect_names:
                        n_connect += 1
                        if not _is_read_only_arg(child):
                            rw.append(child.lineno)
                    if fn.id in from_names and from_names[fn.id][0] is not None:
                        mod, orig = from_names[fn.id]
                        calls.add((mod, orig))
                    else:
                        calls.add((own_stem, fn.id))
                elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    base = fn.value.id
                    if fn.attr == "connect" and base in sqlite_mods:
                        n_connect += 1
                        if not _is_read_only_arg(child):
                            rw.append(child.lineno)
                    if base in mod_names:
                        calls.add((mod_names[base], fn.attr))
                    if base in from_names:  # ``from P import M`` then ``M.f(...)``
                        calls.add((from_names[base][1], fn.attr))
            facts[(relfile, node.name, node.lineno)] = _FuncFacts(
                f"{relfile}:{_qualname(node, parent)}", calls, rw, n_connect)
    return facts


def _reach_funcs(start: Set[tuple], edges: Dict[tuple, Set[tuple]]) -> Set[tuple]:
    seen: Set[tuple] = set()
    todo = list(start)
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        todo.extend(n for n in edges.get(f, ()) if n not in seen)
    return seen


def _qualname(node: ast.AST, parent: Dict[ast.AST, ast.AST]) -> str:
    """Dotted names of the enclosing def/class chain, outermost first
    (``Class.method``, ``outer.inner``): a position-free identity that keeps
    same-named methods of different classes apart.

    Caveat: two defs with the SAME qualname in one file (e.g. one under ``if``
    and one under ``else``, or a redefinition) share a key, so a read moved
    from one to the other is not distinguished -- the scan is identical."""
    parts: List[str] = []
    cur: Optional[ast.AST] = node
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(cur.name)
        cur = parent.get(cur)
    return ".".join(reversed(parts)) or MODULE_FUNC


def _scan_read_sites(package_dir: Path, scan, u2):
    """-> (sites_by_func, site_by_loc) in U2's FuncKey/SiteKey shapes."""
    sites_by_func: Dict[tuple, List[ReadSite]] = {}
    site_by_loc: Dict[tuple, ReadSite] = {}
    for path in sorted(package_dir.rglob("*.py")):
        relfile = u2._relpath(path, package_dir)
        tree = ast.parse(path.read_text(), filename=relfile)
        consts = _module_string_constants(tree)
        for site in _execute_sites(tree, relfile, consts, u2):
            site_by_loc[(site.file, site.line, site.col_offset)] = site
        parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        for node in ast.walk(tree):
            if not isinstance(node, u2._STOP_TYPES):
                continue
            fkey = (relfile, node.name, node.lineno)
            func = _qualname(node, parent)
            shadowed: Set[str] = set()
            scope = node
            while scope is not None:
                if isinstance(scope, u2._STOP_TYPES):
                    shadowed |= _bound_names(scope)
                scope = parent.get(scope)
            sites = _execute_sites(node, relfile, consts, u2, shadowed, func)
            sites_by_func[fkey] = sites
            for site in sites:
                site_by_loc[(site.file, site.line, site.col_offset)] = site
    return sites_by_func, site_by_loc


# ---------------------------------------------------------------------------
# Statement classification (literal kinds only)
# ---------------------------------------------------------------------------

_LEADING_NOISE = re.compile(r"\s+|--[^\n]*(?:\n|$)|/\*.*?\*/", re.DOTALL)
_READ_VERBS = frozenset({"SELECT", "WITH", "VALUES"})
_WRITE_VERBS = frozenset({
    "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER", "VACUUM",
    "ATTACH", "DETACH", "REINDEX", "ANALYZE", "BEGIN", "COMMIT", "END", "ROLLBACK",
    "SAVEPOINT", "RELEASE",
})
_WRITE_WORD_IN_CTE = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_BARE_PRAGMA = re.compile(r"PRAGMA\s+(?:[A-Za-z_]\w*\s*\.\s*)?[A-Za-z_]\w*\s*;?\s*$", re.IGNORECASE)


def _strip_leading_noise(sql: str) -> str:
    pos = 0
    while True:
        m = _LEADING_NOISE.match(sql, pos)
        if not m or m.end() == pos:
            return sql[pos:]
        pos = m.end()


def _classify_literal(sql: str) -> str:
    """-> 'read' | 'pragma_governed' | 'write' | 'pragma_form' | 'unclassified'."""
    body = _strip_leading_noise(sql)
    m = re.match(r"[A-Za-z]+", body)
    verb = m.group(0).upper() if m else ""
    if verb in _READ_VERBS:
        if verb == "WITH" and _WRITE_WORD_IN_CTE.search(body):
            return "write"
        return "read"
    if verb in _WRITE_VERBS:
        return "write"
    if verb == "PRAGMA":
        return "pragma_governed" if _BARE_PRAGMA.match(body) else (
            "write" if "=" in body else "pragma_form")
    return "unclassified"


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------


def _site_sort_key(site_id: str) -> Tuple[str, int]:
    # A failure's site is a line id, except a stale exclusion, which echoes
    # whatever the config declared (possibly the ``file:function`` form).
    file_part, _, line = site_id.rpartition(":")
    return (file_part, int(line)) if line.isdigit() else (file_part, -1)


def _template_key(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _is_line_form(site_id: str) -> bool:
    """``<file>:<line>`` (digits after the last colon) vs ``<file>:<function>``."""
    return site_id.rpartition(":")[2].isdigit()


def scan(package_dir: Path, roots: List[str], exclusions: List[dict],
         write_holders=(), expected_write_sites=None, ro_connect_openers=()) -> dict:
    """See the module docstring. Raises ``write_op_census.CensusInputError``
    for a root that resolves to nothing or a holder that names no function."""
    u2 = _load_u2()
    package_dir = Path(package_dir)
    base = u2._scan_package(package_dir, set())  # U2's call graph, unchanged
    sites_by_func, site_by_loc = _scan_read_sites(package_dir, base, u2)
    view = dataclasses.replace(base, sites_by_func=sites_by_func, site_by_loc=site_by_loc)

    holders: Set[Tuple[str, str]] = set()  # (module-file-stem, function-name)
    for h in write_holders:
        hfile, _, hfunc = h.rpartition(":")
        if not hfile or not hfunc or not any(k[0] == hfile and k[1] == hfunc for k in view.functions):
            raise u2.CensusInputError(f"write holder {h!r} does not name a function in the package")
        holders.add((Path(hfile).stem, hfunc))
    facts = _scan_function_facts(package_dir, u2)
    # A function listed in ``ro_connect_openers`` is declared read-only for every connect in it
    # (its URI is built read-only elsewhere). Stale entries are a config error, like exclusions.
    ro_openers: Set[str] = set()
    for entry in ro_connect_openers:
        site = entry.get("site") if isinstance(entry, dict) else None
        want = entry.get("connects") if isinstance(entry, dict) else None
        counts = [ff.connect_count for ff in facts.values() if ff.key == site]
        # `connects` pins how many connects the entry vouches for, so a writable connect added
        # to a listed function later changes the count and fails loud instead of being waived.
        if (not isinstance(site, str) or not isinstance(entry.get("reason"), str)
                or not isinstance(want, int) or isinstance(want, bool) or want < 1
                or counts != [want]):
            raise u2.CensusInputError(
                f"ro_connect_openers entry {entry!r} needs a string site and reason and an int "
                f"connects >= 1 equal to the function's sqlite3.connect count (found {counts})")
        ro_openers.add(site)
    reached_funcs: Set[tuple] = set()

    reached: Dict[tuple, ReadSite] = {}
    for root_decl in roots:
        start_funcs, extra_sites = u2._resolve_root(root_decl, view)
        reached_funcs |= _reach_funcs(start_funcs, view.edges)
        for site in u2._bfs_reach(start_funcs, view.edges, view.sites_by_func):
            reached[(site.file, site.line, site.col_offset)] = site
        for site in extra_sites:
            reached[(site.file, site.line, site.col_offset)] = site

    # An exclusion names a site as ``<file>:<function-qualname>`` (drift-stable,
    # covers every site in that function) or, still accepted, ``<file>:<line>``.
    excluded = {e["site"]: e for e in exclusions}
    for e in exclusions:
        if not _is_line_form(e["site"]):
            n = e.get("sites")
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                raise u2.CensusInputError(
                    f"function-form exclusion {e['site']!r} needs an integer \"sites\" >= 1 "
                    f"(the exact number of execute sites it covers); got {n!r}")
    reached_names = {s.id for s in reached.values()} | {s.key for s in reached.values()}

    # Committed site lists hold one ``file:function`` entry PER SITE (count is
    # carried by repetition, sorted), so adding or removing a site in the same
    # function changes the file while a line shift cannot.
    templates: Dict[str, List[str]] = {}
    sql_by_key: Dict[str, str] = {}
    governed: List[str] = []
    writes: List[str] = []
    out_of_scope: Set[Tuple[str, str]] = set()  # (site key, reason), one per excluded function
    failures: List[dict] = []

    for site in sorted(reached.values(), key=lambda s: (s.file, s.line, s.col_offset)):
        hit = excluded.get(site.id) or excluded.get(site.key)
        if hit is not None:
            out_of_scope.add((site.key, hit["reason"]))
            continue
        if site.kind in ("literal", "module_literal"):
            verdict = _classify_literal(site.sql)
            if verdict == "read":
                key = _template_key(site.sql)
                templates.setdefault(key, []).append(site.key)
                sql_by_key[key] = site.sql
            elif verdict == "pragma_governed":
                governed.append(site.key)
            elif verdict == "write":
                writes.append(site.key)
            else:
                failures.append({"site": site.id, "kind": verdict})
        else:
            failures.append({"site": site.id, "kind": site.kind})

    # Holder calls: a reached function that calls a registered holder writes on the connection
    # it passes in, wherever the SQL text lives. Counted once per function.
    site_keys = {s.key for s in reached.values()}
    for fkey in sorted(reached_funcs):
        ff = facts.get(fkey)
        if ff is None:
            continue
        if ff.calls & holders:
            if ff.key not in writes:
                writes.append(ff.key)
        elif ff.rw_connect_lines and ff.key not in site_keys and ff.key not in ro_openers:
            # A writable connect with no execute site (so no template, write SQL, governed
            # PRAGMA or exclusion) and no holder call: nothing classifies it.
            for line in ff.rw_connect_lines:
                failures.append({"site": f"{fkey[0]}:{line}", "kind": "unclassified"})

    if expected_write_sites is not None:
        fresh, expected = set(writes), set(expected_write_sites)
        for name in sorted(expected - fresh):
            failures.append({"site": name, "kind": "write_site_missing", "message": f"{name}: {_MISSING_MSG}"})
        for name in sorted(fresh - expected):
            failures.append({"site": name, "kind": "write_site_extra", "message": f"{name}: {_EXTRA_MSG}"})

    for site_id, entry in excluded.items():
        if site_id not in reached_names:
            failures.append({"site": site_id, "kind": "stale_exclusion"})
        elif not _is_line_form(site_id):
            # Every reached execute site of the function counts, classifiable or
            # not, so an added/removed read (or a new variable-SQL one) trips this.
            actual = sum(1 for s in reached.values() if s.key == site_id)
            if actual != entry["sites"]:
                failures.append({"site": site_id, "kind": "exclusion_site_count_mismatch",
                                 "expected": entry["sites"], "actual": actual})

    failures.sort(key=lambda f: (_site_sort_key(f["site"]), f["kind"]))
    return {
        "schema": SCHEMA_VERSION,
        "templates": [
            {
                "key": key,
                "sql": sql_by_key[key],
                "sites": sorted(templates[key]),
            }
            for key in sorted(templates)
        ],
        "authorizer_governed": sorted(governed),
        "write_sites": sorted(writes),
        "declared_out_of_scope": [{"site": k, "reason": r} for k, r in sorted(out_of_scope)],
        "failures": failures,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _committed_payload(result: dict) -> dict:
    """The committed file is the scan minus ``failures`` (always empty there)."""
    return {k: v for k, v in result.items() if k != "failures"}


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Build-time read-template scanner (U4c, #3196).")
    p.add_argument("--package", required=True, metavar="DIR")
    p.add_argument("--config", required=True, metavar="FILE")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--out", metavar="FILE", help="write the template list (only when there are no failures)")
    g.add_argument("--check", metavar="FILE", help="exit 1 if FILE differs from a fresh scan")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    u2 = _load_u2()

    package_dir = Path(args.package)
    if not package_dir.is_dir():
        print(f"engramd_read_scan: error -- package directory not found: {package_dir}", file=sys.stderr)
        return 2
    try:
        config = json.loads(Path(args.config).read_text())
    except (OSError, ValueError) as exc:
        print(f"engramd_read_scan: error -- cannot use config {args.config}: {exc}", file=sys.stderr)
        return 2
    roots = config.get("roots") if isinstance(config, dict) else None
    exclusions = config.get("exclusions", []) if isinstance(config, dict) else None
    if not isinstance(roots, list) or not isinstance(exclusions, list) or not all(
        isinstance(e, dict) and isinstance(e.get("site"), str) and isinstance(e.get("reason"), str)
        for e in exclusions
    ):
        print("engramd_read_scan: error -- config needs 'roots' (list) and 'exclusions' "
              "(list of {site, reason[, sites]})", file=sys.stderr)
        return 2
    holders = config.get("write_holders", [])
    expected = config.get("expected_write_sites")
    openers = config.get("ro_connect_openers", [])
    if expected is None:
        # Mandatory for the CLI: a missing key must not silently switch the check off (#3861).
        print("engramd_read_scan: error -- config needs 'expected_write_sites' (the hand-maintained "
              "exact list of direct write sites)", file=sys.stderr)
        return 2
    if not isinstance(holders, list) or not all(isinstance(h, str) for h in holders) or not (
        isinstance(expected, list) and all(isinstance(e, str) for e in expected)
    ) or not isinstance(openers, list):
        print("engramd_read_scan: error -- 'write_holders' and 'expected_write_sites' must be "
              "lists of strings and 'ro_connect_openers' a list", file=sys.stderr)
        return 2

    try:
        result = scan(package_dir, roots, exclusions, write_holders=holders,
                      expected_write_sites=expected, ro_connect_openers=openers)
    except u2.CensusInputError as exc:
        print(f"engramd_read_scan: error -- {exc}", file=sys.stderr)
        return 2

    if result["failures"]:
        for f in result["failures"]:
            detail = f"  expected={f['expected']} actual={f['actual']}" if "expected" in f else ""
            print(f"engramd_read_scan: FAILURE {f['site']}  kind={f['kind']}{detail}", file=sys.stderr)
            if "message" in f:
                print(f"engramd_read_scan:   {f['message']}", file=sys.stderr)
        print(f"engramd_read_scan: {len(result['failures'])} failure(s); nothing written", file=sys.stderr)
        return 1

    payload = _committed_payload(result)
    if args.check is not None:
        try:
            committed = json.loads(Path(args.check).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"engramd_read_scan: DRIFT -- cannot read {args.check}: {exc}", file=sys.stderr)
            return 1
        if committed != payload:
            print(f"engramd_read_scan: DRIFT -- {args.check} differs from a fresh scan; "
                  "regenerate with --out", file=sys.stderr)
            return 1
        return 0

    Path(args.out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
