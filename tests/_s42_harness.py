"""Shared harness for the unit S-4.2 cells (#5449, part of #2652): the focus tools run in the owner.

Built on the S-4.1 harness (`_s41_harness`): same throwaway homes, in-process owner, spies and fake owner. Only
what differs for focus is here: the flag, the fixture's focus state, the scenarios and the retry classes.

THE NAMES THE CELLS ASSERT (chosen with the cells):

  * flag `engramd.focus_via_owner` (default OFF), independent of `engramd.updates_via_owner`.
  * owner method name = tool name; params exactly {"payload_json": str, "request_id": str}.
  * in `engram_tool_writes`: FOCUS_WRITES (`set()` is the six tools), and the six tools in RETRY_CLASSES,
    `retry_class`, READ_TOOLS and REPLY_FIELDS. TOOL_WRITES stays the fourteen of S-4.1.
"""
from __future__ import annotations

import json
import sqlite3

from _s41_harness import Env, Scenario

PLANT = "PLANT"
FLAG_KEY = "focus_via_owner"
S41_FLAG_KEY = "updates_via_owner"

#: The ONE hand-written list of the unit's tools. The registries are checked against it.
EXPECTED = frozenset({
    "engram_focus", "engram_unfocus", "engram_focus_save", "engram_focus_load", "engram_focus_swap",
    "engram_focus_delete_set",
})

#: The three classes of the failure-shape note; there is no fourth. `focus_swap` with two different names is
#: refused-if-landed (design ruling, issue comment 8123548941): the refusal itself is added by a separate PR
#: into dev, not by this unit.
REFUSED, CONVERGES = "refused_if_landed", "converges"

LIST, SETS = "engram_list_focused", "engram_focus_sets"


class FocusEnv(Env):
    """The S-4.1 store plus a focus state. Template state: sets `alpha` (o0, o1), `beta` (o2, o3), `gamma`
    (o4, o5, the active one) and `delta` (o7 retracted, o6, one missing id)."""

    def _build(self) -> dict:
        i = super()._build()
        self._focus_state(i)
        self._checkpoint(self.template)
        return i

    def _focus_state(self, i):
        for name, a, b in (("alpha", "o0", "o1"), ("beta", "o2", "o3"), ("gamma", "o4", "o5")):
            self._ok("engram_focus", node_ids=f"{i[a]},{i[b]}", reason=f"{PLANT}-reason-{name}")
            self._ok("engram_focus_save", name=name, description=f"{PLANT}-description-{name}")
            if name != "gamma":
                self._ok("engram_unfocus", node_ids=f"{i[a]},{i[b]}")
        conn = sqlite3.connect(str(self.template / "knowledge.db"))
        try:
            conn.execute("UPDATE nodes SET status = 'retracted', is_current = 0 WHERE id = ?", (i["o7"],))
            conn.execute(
                "INSERT INTO focus_sets (name, node_ids, description, created_at, load_count) "
                "VALUES ('delta', ?, ?, ?, 0)",
                (json.dumps([i["o7"], i["o6"], "no-such-node"]), f"{PLANT}-description-delta",
                 "2026-01-01T00:00:00+00:00"))
            conn.commit()
        finally:
            conn.close()

    def set_flag(self, value, key: str = FLAG_KEY):
        from _s41_harness import ABSENT

        path = self.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        section = cfg.setdefault("engramd", {})
        if value is ABSENT:
            section.pop(key, None)
        else:
            section[key] = value
        path.write_text(json.dumps(cfg), encoding="utf-8")


class Focus(Scenario):
    """A S-4.1 `Scenario` plus the retry class the issue's table (as ruled) gives its payload."""

    def __init__(self, name, tool, cls, payload, other, refused, subject, attempted):
        super().__init__(name, tool, payload, other, refused, subject, attempted)
        self.cls = cls


def _fixed(value):
    return lambda i: dict(value)


SCENARIOS = [
    Focus("focus_new", "engram_focus", CONVERGES,
          lambda i: {"node_ids": i["o6"], "reason": f"  {PLANT}-reason  "},
          lambda i: {"node_ids": i["o2"], "reason": f"{PLANT}-other-reason"},
          lambda i: {"node_ids": i["o6"], "reason": "   "},
          lambda i: {"*1": i["o6"]}, [(f"{PLANT}-reason",)]),
    Focus("focus_refresh", "engram_focus", CONVERGES,
          lambda i: {"node_ids": i["o4"], "reason": f"{PLANT}-reason"},
          lambda i: {"node_ids": i["o5"], "reason": f"{PLANT}-reason"},
          lambda i: {"node_ids": "", "reason": f"{PLANT}-reason"},
          lambda i: {"*1": i["o4"]}, [(f"{PLANT}-reason",)]),
    Focus("unfocus", "engram_unfocus", CONVERGES,
          lambda i: {"node_ids": i["o4"]}, lambda i: {"node_ids": i["o5"]}, _fixed({"node_ids": ""}),
          lambda i: {"*1": i["o4"]}, []),
    Focus("save_new", "engram_focus_save", REFUSED,
          _fixed({"name": "epsilon", "description": f"{PLANT}-description"}),
          _fixed({"name": "zeta", "description": f"{PLANT}-description"}),
          _fixed({"name": "BAD NAME"}),
          _fixed({"*1": "epsilon"}), [(f"{PLANT}-description",)]),
    Focus("save_overwrite", "engram_focus_save", CONVERGES,
          _fixed({"name": "alpha", "overwrite": True, "description": f"{PLANT}-description"}),
          _fixed({"name": "beta", "overwrite": True, "description": f"{PLANT}-description"}),
          _fixed({"name": "alpha"}),
          _fixed({"*1": "alpha"}), [(f"{PLANT}-description",)]),
    Focus("load_other", "engram_focus_load", CONVERGES,
          _fixed({"name": "alpha", "if_active": "overwrite"}), _fixed({"name": "beta", "if_active": "overwrite"}),
          _fixed({"name": "alpha"}),
          _fixed({"*1": "alpha"}), []),
    Focus("load_already_active", "engram_focus_load", CONVERGES,
          _fixed({"name": "gamma"}), _fixed({"name": "beta", "if_active": "overwrite"}), _fixed({"name": "nope"}),
          _fixed({"*1": "gamma"}), []),
    Focus("load_with_drops", "engram_focus_load", CONVERGES,
          _fixed({"name": "delta", "if_active": "overwrite"}), _fixed({"name": "beta", "if_active": "overwrite"}),
          _fixed({"name": "delta", "if_active": "sometimes"}),
          _fixed({"*1": "delta"}), []),
    Focus("swap_two", "engram_focus_swap", REFUSED,
          _fixed({"save_as": "epsilon", "load": "alpha", "description": f"{PLANT}-description"}),
          _fixed({"save_as": "epsilon", "load": "beta", "description": f"{PLANT}-description"}),
          _fixed({"save_as": "epsilon", "load": "nope", "description": f"{PLANT}-description"}),
          _fixed({"*1": "epsilon", "*2": "alpha"}), [(f"{PLANT}-description",)]),
    Focus("swap_over_saved", "engram_focus_swap", REFUSED,
          _fixed({"save_as": "alpha", "load": "beta"}), _fixed({"save_as": "alpha", "load": "delta"}),
          _fixed({"save_as": "alpha", "load": "nope"}),
          _fixed({"*1": "alpha", "*2": "beta"}), []),
    Focus("swap_no_load", "engram_focus_swap", CONVERGES,
          _fixed({"save_as": "epsilon", "description": f"{PLANT}-description"}),
          _fixed({"save_as": "zeta"}), _fixed({"save_as": "BAD NAME"}),
          _fixed({"*1": "epsilon"}), [(f"{PLANT}-description",)]),
    Focus("swap_same_name", "engram_focus_swap", CONVERGES,
          _fixed({"save_as": "epsilon", "load": " epsilon ", "description": f"{PLANT}-description"}),
          _fixed({"save_as": "zeta", "load": "zeta"}), _fixed({"save_as": "epsilon", "load": "BAD NAME"}),
          _fixed({"*1": "epsilon"}), [(f"{PLANT}-description",)]),
    Focus("delete_active", "engram_focus_delete_set", REFUSED,
          _fixed({"name": "gamma"}), _fixed({"name": "alpha"}), _fixed({"name": "nope"}),
          _fixed({"*1": "gamma"}), []),
    Focus("delete_inactive", "engram_focus_delete_set", REFUSED,
          _fixed({"name": "beta"}), _fixed({"name": "alpha"}), _fixed({"name": "nope"}),
          _fixed({"*1": "beta"}), []),
]
assert {s.tool for s in SCENARIOS} == EXPECTED

#: Calls that answer without writing. Used by the equality cells only.
NOOPS = [
    ("unfocus_already", "engram_unfocus", lambda i: {"node_ids": i["o0"]}),
    ("unfocus_missing", "engram_unfocus", lambda i: {"node_ids": "no-such-node"}),
    ("focus_missing_only", "engram_focus", lambda i: {"node_ids": "no-such-node", "reason": f"{PLANT}-reason"}),
]


def scenario(name: str) -> Focus:
    return next(s for s in SCENARIOS if s.name == name)


def focus_state(home) -> dict:
    """The focus-related state, read directly: focused ids, the active set name, and each set's members and
    load count."""
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        return {
            "focused": sorted(r[0] for r in conn.execute("SELECT id FROM nodes WHERE focused_at IS NOT NULL")),
            "active": conn.execute("SELECT active_set_name FROM focus_state WHERE singleton_key = 1").fetchone()[0],
            "sets": {n: (sorted(json.loads(ids)), count) for n, ids, count in
                     conn.execute("SELECT name, node_ids, load_count FROM focus_sets")},
        }
    finally:
        conn.close()
