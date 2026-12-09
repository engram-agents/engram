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
  special               a non-empty reason string; the closed list is exactly three.

OWNER GATE and POLARITY. A gate reference is a Name, an Attribute or a Call whose last
identifier contains `owner` or `owned` (case-insensitive), or is in `GATE_HELPERS`. The
recognised polarity forms are the bare gate (positive) and `not <gate>` (negated, flips);
nothing else is recognised: a compound test (`and`/`or`), a comparison, and a gate hidden
behind another name give no polarity, so a site under one of them is not recognised. A
comparison against a falsy constant was searched for in the hook sources and none gates a
site. The flag-OFF branch is the else of a positive gate and the body of a negated gate;
a call in the flag-ON branch is never recognised.
"""
import ast
import functools
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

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

# Gate helpers found in the hook sources. Both also match the substring rule; they are
# listed so a rename of one is a visible edit here.
GATE_HELPERS = frozenset({"_owner_reads_enabled", "_owner_active"})


# ===================================================================== scanner (stub)


@dataclass
class Module:
    path: str
    tree: object = None
    parents: dict = field(default_factory=dict)


@dataclass
class Site:
    module: Module
    call: object
    func: object
    qualname: str
    ordinal: int

    @property
    def key(self):
        return (self.module.path, self.qualname, self.ordinal)


class Population:
    def __init__(self, modules):
        self.modules = list(modules)

    @classmethod
    def from_sources(cls, mapping):
        raise NotImplementedError


def parse_module(source, path):
    raise NotImplementedError


def find_sites(source, path):
    raise NotImplementedError


def find_definitions(source, path):
    raise NotImplementedError


def shapes_holding(site, population=None):
    raise NotImplementedError


def classify(site, population=None):
    raise NotImplementedError


def tracked_py_files():
    raise NotImplementedError


# ============================================================ the named table (empty)

H = "src/engram/hooks/claude/"

# key (path, qualname, ordinal) -> (shape, reason). `reason` is required for `special`.
NAMED_SITES = {}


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
        shape, _reason = entry
        if shape == SPECIAL:
            continue
        holds = shapes_holding(s, population)
        if shape not in holds:
            bad.append(f"{_describe(s)}: table says {shape!r}, the AST gives {holds or NO_SHAPE}")
    assert not bad, f"named shape does not hold: {bad}"


def test_table_uses_only_the_closed_shape_set_and_every_special_has_a_reason():
    assert NAMED_SITES, "the named table is empty"
    for key, (shape, reason) in NAMED_SITES.items():
        assert shape in CLOSED_SHAPES, f"{key}: {shape!r} is not in the closed shape set {CLOSED_SHAPES}"
        if shape == SPECIAL:
            assert isinstance(reason, str) and reason.strip(), f"{key}: a special needs a reason string"


def test_exactly_the_three_named_specials():
    specials = sorted((k[0], k[1]) for k, (shape, _r) in NAMED_SITES.items() if shape == SPECIAL)
    assert specials == [
        (H + "engram-session-start-hook.py", "_main_impl"),
        (H + "engram-surface-hook.py", "_check_db_liveness"),
        (H + "engram-surface-hook.py", "_query_attached_packs"),
    ], specials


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
        def f(p, owner):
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
        def f(p, owner):
            return _owner_conn() if owner else connect_regular_ro(p, timeout=1.0)
    """) == ["ifexp-orelse"]


def test_shape_ifexp_orelse_with_a_gate_helper_call():
    assert _classes("""
        def f(p):
            return _owner_conn() if _owner_active() else connect_regular_ro(p)
    """) == ["ifexp-orelse"]


def test_shape_if_else_branch():
    assert _classes("""
        def f(p, owner):
            if owner:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn
    """) == ["if-else-branch"]


def test_shape_if_else_branch_when_nested_below_the_else():
    assert _classes("""
        def f(p, owner):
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
        def a(p, owner):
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
            owned = read_conn is None
            if not owned:
                conn = connect_regular_ro("p")
            return conn
    """) == [NO_SHAPE] * 3


def test_call_in_the_flag_on_branch_is_not_recognised():
    assert _classes("""
        def a(p, owner):
            return connect_regular_ro(p) if owner else _owner_conn()

        def b(p, owner):
            if owner:
                return connect_regular_ro(p)
            return None
    """) == [NO_SHAPE, NO_SHAPE]


def test_call_inside_the_gate_test_itself_is_not_recognised():
    assert _classes("""
        def a(p, owner):
            if owner or connect_regular_ro(p):
                return 1
            return 2
    """) == [NO_SHAPE]


def test_negated_gate_direct_call_in_the_body_is_recognised_f():
    assert _classes("""
        def a(p, owner):
            if not owner:
                conn = connect_regular_ro(p)
            else:
                conn = _owner_conn()
            return conn

        def b(p, owner):
            return connect_regular_ro(p) if not owner else _owner_conn()
    """) == ["if-else-branch", "ifexp-orelse"]


def test_negated_gate_call_in_its_else_is_not_recognised_g():
    assert _classes("""
        def a(p, owner):
            if not owner:
                conn = None
            else:
                conn = connect_regular_ro(p)
            return conn

        def b(p, owner):
            return _owner_conn() if not owner else connect_regular_ro(p)
    """) == [NO_SHAPE, NO_SHAPE]


def test_double_negation_flips_back_and_compound_tests_are_not_gates():
    assert _classes("""
        def a(p, owner):
            if not not owner:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn

        def b(p, owner, x):
            if owner and x:
                conn = _owner_conn()
            else:
                conn = connect_regular_ro(p)
            return conn

        def c(p, owner):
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


# ---- gated-by-sole-caller (vi) ----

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


def test_vi_a_sole_caller_gated_in_its_else_is_recognised():
    assert _classes(_VI_GATED) == ["gated-by-sole-caller"]


def test_vi_a_sole_caller_gated_by_an_ifexp_or_a_guard_is_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main(owner):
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


def test_vi_b_two_callers_is_not_recognised():
    assert _classes(_VI_GATED + """
    def other(owner):
        return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE]


def test_vi_c_sole_caller_ungated_is_not_recognised():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def main():
            return get_nodes()
    """) == [NO_SHAPE]


def test_vi_d_passed_as_a_callback_or_bare_name_is_not_recognised():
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


def test_vi_e_sole_caller_in_the_flag_on_branch_is_not_recognised():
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


def test_vi_the_gate_must_be_in_the_callers_own_function_no_chains():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        def helper():
            return get_nodes()

        def main(owner):
            return via_owner() if owner else helper()
    """) == [NO_SHAPE]


def test_vi_a_module_level_caller_has_no_function_to_gate_in():
    assert _classes("""
        def get_nodes():
            return connect_regular_ro(DB)

        people = get_nodes()
    """) == [NO_SHAPE]


def test_vi_only_a_module_level_function_qualifies():
    assert _classes("""
        class K:
            def get_nodes(self):
                return connect_regular_ro(DB)

        def main(owner, k):
            return via_owner() if owner else k.get_nodes()
    """) == [NO_SHAPE]


def test_vi_another_unguarded_opener_path_inside_the_function_breaks_it():
    assert _classes("""
        def get_nodes():
            a = connect_regular_ro(DB)
            b = connect_regular_ro(DB)
            return a, b

        def main(owner):
            return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE, NO_SHAPE]
    assert _classes("""
        def get_nodes():
            keep = connect_regular_ro
            return connect_regular_ro(DB)

        def main(owner):
            return via_owner() if owner else get_nodes()
    """) == [NO_SHAPE]


def test_vi_the_sole_reference_is_counted_across_the_whole_population():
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


def test_vi_a_string_that_names_the_function_is_not_a_reference():
    assert _classes(_VI_GATED + """
    REGISTRY = {"sites": ["m.py:get_nodes"]}
    """) == ["gated-by-sole-caller"]


def test_vi_the_sole_caller_may_live_in_another_file():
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
