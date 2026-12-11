"""viz.agents — agent discovery, resolution, and config-merge
(engram-alpha#2555 PR A, pure relocation of viz_server.py's agent-registry
functions).

engram#5100 slice 4: the registry no longer holds a live store. A seat is a
directory of the snapshot root (``--snapshot-root``), registered as
``{"name", "label", "snapshot", "unavailable", "own"}``; ``snapshot`` is the
``latest.db`` path, and every read goes through ``viz.data.snapshot_reader``
(``resolve_snapshot`` below), which re-runs every check at every open. The
seat viz runs as is also registered (``own``): its own view comes from the
home the home resolver gives, never from a flag. ``--db`` and a config ``db``
entry are refused at startup.

Owns the package-wide mutable agent registry: ``AGENTS`` and
``DEFAULT_AGENT`` are REASSIGNED (not mutated in place) by
``_refresh_agents_if_stale`` below and by ``viz.server.main`` at
startup. Every OTHER module that reads them must do so via attribute
access on this module (``import viz.agents as viz_agents`` then
``viz_agents.AGENTS`` / ``viz_agents.DEFAULT_AGENT``) -- NEVER
``from viz.agents import AGENTS``, which would bind a reference to
whatever dict object existed at import time and go stale the moment
this module reassigns its own module-level name. See data/stats.py's
module docstring for a concrete instance of this hazard, found while
splitting this file.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qs

from .data import snapshot_reader as _sr

try:  # flat runtime module: installed plugin / src/engram on sys.path (the sqlite_ro.py pair; #3863 step 3c-i)
    from engram_home_resolver import engram_home, engram_home_or_none
except ImportError:  # source checkout with only `src` on PYTHONPATH: same file, package-qualified
    from engram.engram_home_resolver import engram_home, engram_home_or_none

# Renamed from the original "viz_server.discover" to match this module's
# new home -- a diagnostic-only name (log filtering), not part of the
# byte-identical served-output contract this PR's acceptance gates check.
_disc_log = logging.getLogger("viz.agents.discover")

# #3863 step 3c-i (the rulings: engram_home_resolver's docstring): viz is a process entry point, so a RELATIVE
# ENGRAM_HOME raises ValueError here, at import, naming the value (no wrapper; not an ImportError, so the fallback
# import above does not swallow it).
_ENGRAM_HOME = str(engram_home())
DEFAULT_PORT = 5001

# Agent registry — populated in main() from --snapshot-root and --config.
# Maps name -> {"name": str, "label": str, "snapshot": str | None (the checked latest.db path),
# "unavailable": str | None (the reason discovery already found), "own": bool}.
AGENTS: dict = {}
DEFAULT_AGENT: str = ""

# The snapshot root (--snapshot-root), or None. Read at every discovery and every open.
SNAPSHOT_ROOT: "str | None" = None

DB_REFUSAL = (
    "--db is no longer accepted: viz does not open a live store (engram#5100). Name the "
    "snapshot root instead: --snapshot-root <dir> (the directory the host's publish steps fill, "
    "one subdirectory per seat)."
)
CONFIG_DB_REFUSAL = (
    "a viz --config entry may not carry 'db': viz does not open a live store (engram#5100). "
    "Remove the 'db' key and launch with --snapshot-root <dir>; a config entry may still set "
    "'label'."
)

# ---------------------------------------------------------------------------
# Live agent registry cache — refreshed on a TTL so newly-published seats appear
# in the UI without restarting the viz server.  Seeded by configure_agents_from_args;
# refreshed by _refresh_agents_if_stale() at every registry read that drives the UI.
# ---------------------------------------------------------------------------

_AGENT_CACHE_TTL_SECONDS: float = 45.0
_AGENT_CACHE_TS: float = 0.0  # time.monotonic() of last successful scan; 0 → never

# Startup mode — set by configure_agents_from_args so _refresh_agents_if_stale replays it.
# "own_only"  → no snapshot root: the own seat alone; static.
# "discover"  → root scan (+ --config overrides); re-scan on TTL.
# "config"    → --no-autodetect --config: only the config-named seats (+ own); re-scan on TTL.
_AGENT_STARTUP_MODE: str = ""
_AGENT_STARTUP_CONFIG: str = ""  # --config path for modes that need it


def _own_agent_name() -> str:
    """Return the agent_name from $ENGRAM_HOME/config.json, or '' on any error.

    $ENGRAM_HOME defaults to ~/.engram when the env var is absent.  Never
    raises — callers treat a blank return as "own agent unknown, fall back".
    """
    try:
        home = engram_home_or_none()  # #3863 step 3c-i: a refused (relative) value -> own agent unknown
        if home is None:
            return ""
        config_path = os.path.join(str(home), "config.json")
        with open(config_path) as f:
            cfg = json.load(f)
        name = cfg.get("agent_name", "")
        return name if isinstance(name, str) else ""
    except Exception:
        return ""


def _pick_default(agents: dict) -> str:
    """Pick the default agent for auto-detect mode.

    Preference order:
    1. The launching context's own agent ($ENGRAM_HOME/config.json agent_name),
       if present among *agents*.
    2. Alphabetically first agent name (deterministic fallback).

    Returns '' when *agents* is empty (callers should handle that case).
    """
    if not agents:
        return ""
    own = _own_agent_name()
    if own and own in agents:
        return own
    return sorted(agents.keys())[0]


def own_home():
    """The home the home resolver gives, or None. The only source of the own seat's home: never a
    flag, never the snapshot root."""
    try:
        return engram_home_or_none()
    except Exception:
        return None


def _entry(name, label=None, snapshot=None, unavailable=None, own=False) -> dict:
    return {"name": name, "label": label or name, "snapshot": snapshot,
            "unavailable": unavailable, "own": own}


def _load_config(path: str) -> tuple[dict, str]:
    """Parse a config JSON that names agents. Returns (agents_dict, default_name).

    Schema: {"agents": [{"name": str, "label": str (optional)}, ...], "default": str (optional)}.
    A 'db' key is refused (engram#5100): viz opens no live store.
    """
    with open(path) as f:
        cfg = json.load(f)
    raw_agents = cfg.get("agents", [])
    if not raw_agents:
        raise ValueError(f"{path}: 'agents' list is empty or missing")
    agents = {}
    for a in raw_agents:
        if "name" not in a:
            raise ValueError(f"{path}: agent missing required key 'name': {a!r}")
        if "db" in a:
            raise ValueError(f"{path}: {CONFIG_DB_REFUSAL}")
        name = a["name"]
        agents[name] = _entry(name, a.get("label", name))
    default = cfg.get("default") or next(iter(agents))
    if default not in agents:
        raise ValueError(f"{path}: default '{default}' is not in the agents list")
    return agents, default


def discover_agents(snapshot_root=None) -> dict:
    """The seats of the snapshot root: one registry entry per immediate subdirectory.

    Opens nothing: it lists the root (after the root and chain checks, at every call) and
    registers each directory under its own name, carrying the ``latest.db`` path and, for a
    directory whose name or type already earns a refusal, the reason. It looks at no home, no
    ``knowledge.db`` and no config.json. Never raises: an unusable root is an empty result (the
    reason is shown per seat, at the next open).
    """
    root = snapshot_root if snapshot_root is not None else SNAPSHOT_ROOT
    if not root:
        return {}
    try:
        seats = _sr.list_seats(root)
    except _sr.Refused as exc:
        _disc_log.debug("discover_agents: root %s refused: %s", root, exc)
        return {}
    except Exception as exc:
        _disc_log.debug("discover_agents: listing %s failed: %s", root, exc)
        return {}
    out = {}
    for seat in seats:
        out[seat.name] = _entry(
            seat.name, snapshot=os.path.join(seat.path, _sr.SHARED_FILE),
            unavailable=seat.refusal.reason if seat.refusal else None)
    return out


def _merge_config_over_discovered(discovered: dict, config_path: str) -> tuple[dict, str]:
    """Layer an explicit config file on top of a discovered agent registry.

    Merge semantics (discovery is the base, config is the override layer):
    1. Start from 'discovered'.
    2. Apply 'exclude' list — drop named agents.
    3. For each entry in config 'agents': a discovered name gets its label overridden; an
       undiscovered name is skipped with a warning (there is no live store to add it by). A
       'db' key is refused outright (engram#5100).
    4. Default: config 'default' field wins; else `_pick_default`.

    Returns (merged_agents_dict, default_name).
    """
    with open(config_path) as f:
        cfg = json.load(f)

    agents = {k: dict(v) for k, v in discovered.items()}

    for a in cfg.get("agents", []):
        if "db" in a:
            raise ValueError(f"{config_path}: {CONFIG_DB_REFUSAL}")

    for name in cfg.get("exclude", []):
        if name in agents:
            agents.pop(name)
        else:
            _disc_log.debug("_merge_config: exclude '%s' not in registry, ignoring", name)

    for a in cfg.get("agents", []):
        name = a.get("name")
        if not name:
            continue
        if name in agents:
            if "label" in a:
                agents[name]["label"] = a["label"]
        else:
            _disc_log.warning(
                "_merge_config: agent '%s' is not a seat of the snapshot root — skipping", name)

    explicit_default = cfg.get("default")
    if explicit_default:
        if explicit_default not in agents:
            raise ValueError(
                f"{config_path}: default '{explicit_default}' is not in the "
                "merged agent registry"
            )
        default = explicit_default
    else:
        default = _pick_default(agents)

    return agents, default


def _with_own_seat(agents: dict) -> dict:
    """Mark the seat viz runs as. It is the root directory named like the own agent (exact, or
    lower-cased: the directory pattern has no capitals); if there is none, the own seat is added
    by itself so its own view is still shown. No own home (or no own agent name) adds nothing."""
    home = own_home()
    if home is None:
        return agents
    own_name = _own_agent_name() or "default"
    for key in (own_name, own_name.lower()):
        if key in agents:
            agents[key]["own"] = True
            return agents
    agents[own_name] = _entry(own_name, own=True)
    return agents


def _build_registry(config_path: str, autodetect: bool) -> tuple[dict, str]:
    """The registry as of now: root seats, config overrides, the own seat."""
    found = discover_agents(SNAPSHOT_ROOT)
    if config_path:
        if autodetect:
            agents, default = _merge_config_over_discovered(found, config_path)
        else:
            named, default = _load_config(config_path)
            agents = {n: {**found[n], "label": named[n]["label"]} for n in named if n in found}
            default = default if default in agents else ""
    else:
        agents, default = found, ""
    agents = _with_own_seat(agents)
    if not default or default not in agents:
        default = _pick_default(agents)
    return agents, default


def _refresh_agents_if_stale(ttl_seconds: float | None = None) -> None:
    """Refresh AGENTS/DEFAULT_AGENT when the cache is older than ttl_seconds.

    Clock: time.monotonic() — patchable in tests via unittest.mock.patch. Modes that re-scan the
    snapshot root: discover, config. Fail-safe: on any exception, keep the last-good registry
    and log a warning so the calling request still succeeds. A scan that finds no seat while the
    registry holds some is a transient failure (or a refused root, which every open reports per
    seat): keep last-good.
    """
    global AGENTS, DEFAULT_AGENT, _AGENT_CACHE_TS

    ttl = ttl_seconds if ttl_seconds is not None else _AGENT_CACHE_TTL_SECONDS
    now = time.monotonic()
    if now - _AGENT_CACHE_TS <= ttl:
        return  # within TTL — cache hit

    if _AGENT_STARTUP_MODE in ("own_only", ""):
        return

    try:
        new_agents, new_default = _build_registry(
            _AGENT_STARTUP_CONFIG, _AGENT_STARTUP_MODE == "discover")
        if not any(not e.get("own") for e in new_agents.values()) and any(
                not e.get("own") for e in AGENTS.values()):
            _AGENT_CACHE_TS = now
            return
        AGENTS = new_agents
        DEFAULT_AGENT = new_default
        _AGENT_CACHE_TS = now
        _disc_log.debug(
            "_refresh_agents_if_stale: refreshed registry (%d agents, default=%r)",
            len(AGENTS), DEFAULT_AGENT,
        )
    except Exception as exc:
        _disc_log.warning(
            "_refresh_agents_if_stale: refresh failed, keeping last-good registry: %s", exc
        )
        _AGENT_CACHE_TS = now  # avoid hammering on persistent failure


def _resolve_agent(query_string: str) -> tuple[str, str]:
    """Pick an agent given the query string. Returns (name, registered) where `registered` is
    the name when it is a registered seat and "" when it is not.

    Falls back to DEFAULT_AGENT when ?agent is omitted. Returns (requested_name, "") when ?agent
    names something unregistered, so the handler can surface a clear error instead of silently
    swapping in the default.
    """
    _refresh_agents_if_stale()
    qs = parse_qs(query_string or "")
    requested = qs.get("agent", [None])[0]
    name = requested or DEFAULT_AGENT
    if name in AGENTS:
        return name, name
    return name or "", ""


def configure_agents_from_args(args) -> None:
    """Resolve AGENTS/DEFAULT_AGENT/SNAPSHOT_ROOT/_AGENT_STARTUP_MODE/_AGENT_STARTUP_CONFIG from
    parsed CLI args, and seed _AGENT_CACHE_TS so the first live-refresh check is a cache hit
    (engram-alpha#2754 PR B). Shared by ``viz.server`` and ``viz.workbench`` so both resolve the
    identical set from the same flags.

    *args* exposes ``.snapshot_root``, ``.config``, ``.no_autodetect`` and ``.db``. Raises
    ``ValueError`` (the callers turn it into ``parser.error``) for ``--db`` of any value, for a
    config 'db' entry, and for a ``--snapshot-root`` that fails the root checks, each naming the
    flag. Mutates THIS module's own globals, never attributes of another module.
    """
    global AGENTS, DEFAULT_AGENT, SNAPSHOT_ROOT, _AGENT_STARTUP_MODE, _AGENT_STARTUP_CONFIG, \
        _AGENT_CACHE_TS

    if getattr(args, "db", None):
        raise ValueError(DB_REFUSAL)
    root = getattr(args, "snapshot_root", None)
    if root:
        root = os.path.abspath(os.path.expanduser(root))
        try:
            _sr.check_root(root)
        except _sr.Refused as exc:
            raise ValueError(f"--snapshot-root {root}: {exc.reason}: {exc.detail}")
    SNAPSHOT_ROOT = root or None
    config = getattr(args, "config", None) or ""
    autodetect = not getattr(args, "no_autodetect", False)

    if not root and not config:
        mode = "own_only"
    else:
        mode = "discover" if autodetect else "config"
    new_agents, new_default = _build_registry(config, autodetect)
    AGENTS, DEFAULT_AGENT = new_agents, new_default
    _AGENT_STARTUP_MODE = mode
    _AGENT_STARTUP_CONFIG = config

    # Seed the live-refresh cache timestamp so the first request is a cache hit.
    _AGENT_CACHE_TS = time.monotonic()


def resolve_snapshot(name: str, *, now=None):
    """The open snapshot (or the named reason) a page reads for the registered seat `name`:
    ``viz.data.snapshot_reader.Resolved``, a context manager. Every check runs at every call."""
    entry = AGENTS.get(name)
    if entry is None:
        return _sr.Resolved(None, "unknown_agent", [])
    is_own = bool(entry.get("own"))
    return _sr.resolve_seat(SNAPSHOT_ROOT, name, is_own=is_own,
                            home=own_home() if is_own else None, now=now)


def node_count(snapshot) -> int:
    """The current-node count of an open snapshot, the same query for every view."""
    return snapshot.conn.execute("SELECT COUNT(*) FROM nodes WHERE is_current = 1").fetchone()[0]


def get_agents_meta() -> list:
    """Per-agent status for /api/agents (drives the UI dropdown): the file's view, built_at,
    stale and future flags, the notes a page must show, and the reason when unavailable."""
    _refresh_agents_if_stale()
    out = []
    for name, info in AGENTS.items():
        entry = {"name": name, "label": info.get("label", name), "snapshot": info.get("snapshot"),
                 "own": bool(info.get("own"))}
        try:
            with resolve_snapshot(name) as res:
                entry["notes"] = list(res.notes)
                if res.snapshot is None:
                    entry.update(available=False, error=res.unavailable, detail=res.detail,
                                 current_node_count=0)
                else:
                    snap = res.snapshot
                    entry.update(snap.freshness())
                    entry["available"] = True
                    entry["current_node_count"] = node_count(snap)
        except Exception as e:
            entry.update(available=False, error=f"unavailable: {type(e).__name__}: {e}",
                         current_node_count=0)
        out.append(entry)
    return out
