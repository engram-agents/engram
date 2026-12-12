#!/usr/bin/env python3
"""
viz.server — ENGRAM Visualization Server entry point
(engram-alpha#2555 PR A, pure relocation of viz_server.py's ``Handler``
class + ``main()``, byte-identical served-output contract).

Serves a D3.js force-directed graph of an ENGRAM knowledge graph in the
browser. Stdlib-only. Viz opens no live store (engram#5100, slice 4): it reads only
the files each seat's owner publishes. Modes:

* Snapshot root (--snapshot-root DIR): every immediate subdirectory of DIR is a seat;
  ``DIR/<name>/latest.db`` is what its pages read (the root's checks run at every open).
  The seat viz runs as also shows its own view (``<ENGRAM_HOME>/snapshots/own.db``, the
  home from the home resolver). An optional --config layered on top overrides labels /
  default / exclude (a 'db' key in it is refused).
* No flags: only the own seat, if it publishes an own view.
* Explicit-only (--no-autodetect --config PATH): only the config-named seats (+ own).
* --db is REFUSED, whatever its value: viz does not open a knowledge.db or a snapshot
  by path. The replacement is --snapshot-root.

Usage (module invocation — see the INVOCATION NOTE below for why this is
the shape this file expects, not direct script execution):
    python -m viz.server --snapshot-root /srv/engram-snapshots
    python -m viz.server --snapshot-root DIR --config /path/to/agents.json   # overrides
    python -m viz.server --no-autodetect --snapshot-root DIR --config agents.json

INVOCATION NOTE (engram-alpha#2555 PR A): the original ``viz_server.py`` was
a single flat file with no relative imports, so it could be run directly
(``python viz_server.py``). This module imports its siblings
(``shell``, ``routes``, ``agents``, ``data.*``) via RELATIVE imports (the
same convention every other module in this package uses — see
``viz/agents.py``'s own docstring for why), which only resolve when this
file is imported as part of the ``viz`` package — i.e. run as
``python -m viz.server`` (or ``python -m engram.viz.server`` from a source
checkout where ``engram`` is itself an importable top-level package), NEVER
as a bare ``python .../viz/server.py`` script. The deployed plugin bundle
ships as a FLAT tree (``viz/``, ``engram_stats.py``, ``engram_core.py``,
``tools/`` etc. all siblings directly under the plugin root — there is no
``engram/`` wrapper package there, confirmed by grep: nothing in this
codebase imports anything as ``engram.<x>``), so the deployed invocation is
``python -m viz.server`` with the plugin root as the working directory
(``-m`` adds the CURRENT WORKING DIRECTORY to ``sys.path``, which is what
makes the ``viz`` package resolvable) — see ``tools/operator-setup-viz.sh``
and the systemd/launchd templates, which already set
``WorkingDirectory``/cwd to the plugin root for exactly this reason.

Deployment / restart model (operator-launched, not agent-managed):
    Where several agents' graphs are served, this server is normally started by the OPERATOR
    (a privileged user with read access to every agent's ENGRAM data directory)
    via a small launch script or command — NOT by an individual agent, whose
    user typically lacks the cross-agent read access that auto-detect and
    --config need. The process is long-lived: started once, outside any agent
    session, and it keeps running across agent restarts and upgrades.

    Consequences for an agent operating on the codebase:
    * You generally CANNOT restart this server yourself — it runs under a
      different user, so `pkill`/relaunch will fail on permissions (and you
      should not try; it is shared infrastructure you do not own). Ask the
      operator to re-run their launch script instead.
    * After an upgrade that changes THIS file (or any of its sibling
      modules), the running process keeps executing the OLD code until the
      operator restarts it — the source on disk being new is not enough. So
      the correct post-upgrade action is: ask the operator to restart, then
      confirm the new code is live via GET /api/health (a `health_score`
      field means it responded).
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import agents as viz_agents
from . import cors as viz_cors
from . import footer
from . import routes
from . import shell
from . import static_serve
from . import urls as viz_urls
from . import version_info as viz_version_info
from .data import calibration as viz_calibration_data
from .data import config as viz_config_data
from .data import graph as viz_graph_data
from .data import health as viz_health_data
from .data import health_v2 as viz_health_v2_data
from .data import moments as viz_moments_data
from .data import schema as viz_schema_data
from .data import snapshot_reader as viz_snapshot_reader
from .data import stats as viz_stats_data

# ---------------------------------------------------------------------------
# Static assets (engram-alpha#2555 PR B amendment-1, requirement 5): CSS/JS
# served from one real /static/<filename> route with cache headers, instead
# of PR A's baked-into-Python-string-constants shape.
#
# engram-alpha#2754 PR B: the actual path-traversal-guarded serving logic +
# _STATIC_DIR/_STATIC_CONTENT_TYPES/_STATIC_CACHE_CONTROL now live in
# viz.static_serve, shared with viz.workbench (the new :5021 Curve
# Workbench entry point this same PR adds) so both processes serve the
# same flat viz/static/ directory through ONE code path -- see that
# module for the constants/logic itself.
# ---------------------------------------------------------------------------

# R5.5 opt-in access log: a module-level path, unset (None) by default --
# behavior is UNCHANGED (Handler.log_message stays a no-op) unless the
# server is started with --access-log <path> (see main()). A plain module
# attribute (not a class-level constant) so tests can set
# `viz_server._ACCESS_LOG_PATH` directly the same way other startup state
# in this module (viz_agents.AGENTS etc.) is monkeypatched, without going
# through argparse/main().
_ACCESS_LOG_PATH: "str | None" = None


# ---------------------------------------------------------------------------
# Startup-captured version report (engram-alpha#2531): which commit this
# RUNNING PROCESS actually loaded, resolved ONCE at import time and cached --
# never re-read per request (a checkout can move commits/branches under a
# long-lived process; GET /api/version below always answers about what was
# loaded at startup, not about the checkout's current state).
#
# `_VERSION_INFO_DIR` is kept as a separate module attribute (not folded
# into the capture, discarded) specifically so tests can monkeypatch it
# alongside `_VERSION_INFO` when exercising a scratch git repo, the same
# pattern this module already uses for `_ACCESS_LOG_PATH` /
# `viz_agents.AGENTS` (direct module-attribute monkeypatching rather than
# routing every test through argparse/main()).
# ---------------------------------------------------------------------------

_VERSION_LOGGER = logging.getLogger("viz.server.version")


def _capture_and_log_version_info(start_path: "str | Path | None" = None) -> dict:
    """Capture version info (see viz.version_info.capture_version_info) and
    log it: exactly one INFO line carrying all four fields, plus a WARNING
    line iff the capture came back with a "warning" (non-dev/main branch,
    or a dirty checkout). Startup always succeeds regardless -- this never
    raises (capture_version_info itself never raises).

    PR #3174: when the capture comes back with a null ``sha`` for a reason
    meaning "genuinely no tracking checkout" (``is_plugin_fallback_reason``
    -- not tracked / not a git checkout, as opposed to a checkout that
    exists but git couldn't read), and ``.deployed-version`` names a real
    ``alpha_sha``, the returned dict additionally carries a
    ``"plugin": {"alpha_sha": ..., "alpha_dirty": ...}`` block -- the same
    ``.deployed-version`` reader ``viz.footer``'s plugin-shape rendering
    uses (``read_deployed_version``, moved to ``viz.version_info`` so both
    callers share one reader). ``info["reason"]`` is left exactly as
    ``capture_version_info`` returned it -- this only ADDS the ``"plugin"``
    key, never replaces the reason string."""
    info = viz_version_info.capture_version_info(start_path)
    if info.get("sha") is None and viz_version_info.is_plugin_fallback_reason(
        info.get("reason")
    ):
        dv = viz_version_info.read_deployed_version()
        alpha_sha = dv.get("alpha_sha", "")
        if alpha_sha and alpha_sha != "unknown":
            info = dict(info)
            info["plugin"] = {
                "alpha_sha": alpha_sha,
                "alpha_dirty": dv.get("alpha_dirty", ""),
            }
    _VERSION_LOGGER.info(
        "viz server version: sha=%s branch=%s dirty=%s started_at=%s",
        info.get("sha"), info.get("branch"), info.get("dirty"), info.get("started_at"),
    )
    if "warning" in info:
        _VERSION_LOGGER.warning("viz server startup warning: %s", info["warning"])
    return info


_VERSION_INFO_DIR = Path(__file__).resolve().parent
_VERSION_INFO: dict = _capture_and_log_version_info(_VERSION_INFO_DIR)


# ---------------------------------------------------------------------------
# Curve Workbench data (engram-alpha#2727) -- developer-tier only.
#
# engram-alpha#2754 PR B moved the Curve Workbench PAGE (and its dev-tier
# header link) off :5001 entirely, onto its own standalone entry point
# (viz.workbench, :5021 by default) -- see that module for the page-serving
# side of this feature, and its own docstring for the judgment call on
# whether a tier gate is still needed there (short answer: no, launching
# that module at all is itself the gate). The OLD, now-removed
# _workbench_available() gated THREE things at once (the health.html header
# link, the /health/workbench page route, and this one API endpoint); with
# the first two gone, only this endpoint's gate survives here, scoped down
# to what it alone still needs: viz.data.health_workbench's importability
# (NOT the page template's presence, which is irrelevant to an API
# response). :5001 still serves /api/health/v2/model per the issue's own
# text (only the workbench PAGE and header LINK leave :5001) -- but
# viz/data/health_workbench.py itself remains dev-tier-only
# (src/build/packaging/tiers.json), so an unconditional top-level import
# here would ImportError-crash a convenience/essential-tier :5001 process
# at import time. This lazy, function-scoped import is what the OLD
# _workbench_available() used for the same reason (see
# src/build/engine/README.md, "Known gaps" #3: "Lazy imports are invisible
# to the tier-closure check") -- lets this "convenience"-tier module
# reference a "dev"-tier-only sibling without tripping
# test_import_dep_tier_consistency's "importer and importee must ship at
# the same tier" rule, which only walks TOP-LEVEL module-scope imports.
# ---------------------------------------------------------------------------


def _health_workbench_model_available() -> bool:
    """True iff viz.data.health_workbench is importable in this process --
    i.e. this build shipped the Curve Workbench's dev-tier data module. A
    plain function (not a cached module-level constant) so tests can
    monkeypatch it directly to simulate flipping the tier gate on/off,
    without needing to fake the filesystem or reinstall a different tier."""
    try:
        from .data import health_workbench as _  # noqa: F401
    except ImportError:
        return False
    return True


class Handler(viz_cors.SameOriginGuard, BaseHTTPRequestHandler):
    # HTTP/1.1 persistent connections -- required for ThreadingHTTPServer's
    # concurrency to actually help a slow-client scenario (engram-alpha#2866
    # fix 2): the default HTTP/1.0 closes the connection after every response
    # regardless of threading. Every response MUST send an accurate
    # Content-Length (or use chunked encoding) once this is set, or a client
    # will hang waiting for data that never comes since the connection is no
    # longer closed as an end-of-response signal -- see _json()/_html() below,
    # both of which already compute Content-Length from the actual bytes
    # written on the wire (post-gzip for _json(), per fix 1).
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # R5.5: opt-in access log, off by default (unchanged behavior --
        # still suppresses BaseHTTPRequestHandler's own stderr access log
        # unless --access-log <path> was passed at startup, see main()).
        # BaseHTTPRequestHandler.log_request() (called from send_response
        # for every response on this Handler) invokes this with
        # args = (self.requestline, str(code), size) -- args[1] is the
        # status code as a string; method/path are read from self.command/
        # self.path directly rather than re-parsed out of `fmt`/args[0],
        # since both are already live attributes on this same instance at
        # call time.
        if not _ACCESS_LOG_PATH:
            return
        start = getattr(self, "_access_log_start", None)
        duration_ms = (time.monotonic() - start) * 1000.0 if start is not None else 0.0
        status = args[1] if len(args) > 1 else "-"
        remote = self.client_address[0] if self.client_address else "-"
        ts = datetime.now(timezone.utc).isoformat()
        line = f"{ts} {self.command} {self.path} {status} {duration_ms:.2f} {remote}\n"
        try:
            with open(_ACCESS_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass  # best-effort logging only -- never fail the request over it

    def do_GET(self):
        self._access_log_start = time.monotonic()
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/static/"):
            static_serve.serve_static(self, path[len("/static/"):])
            return

        if path == "/api/agents":
            self._json({"agents": viz_agents.get_agents_meta(),
                        "default": viz_agents.DEFAULT_AGENT})
            return

        if path == "/api/version":
            # engram-alpha#2531: serves the value captured ONCE at startup
            # (see _VERSION_INFO above) -- deliberately NEVER re-reads git
            # per request. Not agent-scoped (no ?agent= handling), same as
            # /api/agents and /api/schema.
            self._json(dict(_VERSION_INFO))
            return

        if path in routes.PAGE_ROUTES:
            # Nav rendering happens HERE, at request time, not at import
            # time in shell.py (engram-alpha#2555 PR B amendment-1,
            # requirement 2 + 3) -- the active tab is a property of the
            # matched route, and each nav link must carry the EFFECTIVE
            # agent through via url_for(), not some import-time default.
            # See shell.py's module docstring for the full two-phase
            # (import-time shell + request-time nav splice) architecture.
            #
            # RESOLVED agent, not the raw ?agent= param -- deliberate fix
            # over the coder-fairy's first cut, which carried through only
            # an EXPLICIT ?agent= and left it absent otherwise, banking on
            # every page independently re-resolving to the SAME default.
            # That holds only while DEFAULT_AGENT is stable across the two
            # requests; agents.py's own _refresh_agents_if_stale() means it
            # is NOT always stable (a TTL-driven re-discovery can promote a
            # different agent to "first alphabetically" between two page
            # loads in the same session) -- exactly the "switching pages
            # silently changes which graph you're looking at" confusion
            # this whole feature exists to remove. _resolve_agent() already
            # does the right fallback (explicit ?agent= else DEFAULT_AGENT,
            # or the exact requested name unresolved-and-unmodified if it
            # names an unregistered agent, never silently swapped) -- reuse
            # its result rather than re-deriving a narrower one here.
            agent_param, page_agent = viz_agents._resolve_agent(parsed.query)
            active_tab = viz_urls.route_name_for_path(path)
            # route_name_for_path's own docstring says a None here would
            # mean routes.PAGE_ROUTES and urls._ROUTE_PATHS have drifted
            # apart, "a bug worth surfacing loudly" -- but nothing DID
            # surface it loudly until this assert (reviewer-fairy finding,
            # PR#2564): without it, None flowed silently into _render_nav
            # and rendered a nav bar with no tab bolded, not the loud
            # failure the docstring promised. `path in routes.PAGE_ROUTES`
            # was already checked one line above (the `if` this block is
            # inside), so a None here can only mean the two tables drifted.
            assert active_tab is not None, (
                f"routes.PAGE_ROUTES and urls._ROUTE_PATHS have drifted: "
                f"{path!r} is a known page route but url_for's registry "
                f"doesn't know its route name"
            )
            # Moments tab + page are hidden unless the resolved agent's snapshot
            # is an own view with moments (engram-alpha#3511). A failing read hides
            # the tab rather than breaking every page's nav.
            has_moments = False
            if page_agent:
                try:
                    with viz_agents.resolve_snapshot(page_agent) as res:
                        if res.snapshot is not None:
                            has_moments = viz_moments_data.has_moments(res.snapshot)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "moments read failed for %r", agent_param, exc_info=True)
            if path == "/moments" and not has_moments:
                # Preserve an EXPLICIT ?agent= only (same as the nav's
                # carry-through for a request that named one).
                explicit = parse_qs(parsed.query or "").get("agent", [None])[0]
                self.send_response(302)
                self.send_header("Location", viz_urls.url_for("graph", agent=explicit))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            nav_html = shell._render_nav(active_tab, agent=agent_param,
                                         show_moments=has_moments)
            # Footer's data-provenance half needs the SELECTED agent's own
            # data directory (the own seat's home), not the
            # process's default -- same resolved-agent value the nav just
            # used, per the per-selected-agent ruling on forum #389.
            # Only the own seat has a data directory this process may name; any other
            # seat's footer says "unversioned" rather than guess.
            data_dir = (str(viz_agents.own_home())
                        if page_agent and viz_agents.AGENTS[page_agent].get("own")
                        and viz_agents.own_home() is not None else None)
            footer_html = footer.render_footer(data_dir)
            page = (
                routes.PAGE_ROUTES[path]
                .replace(shell._NAV_PLACEHOLDER, nav_html)
                .replace(shell._FOOTER_PLACEHOLDER, footer_html)
            )
            self._html(page)
            return

        # Endpoints below are agent-scoped.
        agent_name, known = viz_agents._resolve_agent(parsed.query)

        if path == "/api/graph":
            if not known:
                self._json({"nodes": [], "edges": [],
                            "error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name})
            else:
                # engram-alpha#2866 fix 4: serve the INDEX payload here, not
                # get_graph's full one -- ~7x smaller on the wire. A clicked
                # node's full data is fetched on demand via /api/node below.
                self._json(self._page(agent_name, viz_graph_data.get_graph_index,
                                      {"nodes": [], "edges": []}))
        elif path == "/api/node":
            # engram-alpha#2866 fix 4: GET /api/node?id=<id>&agent=<a> --
            # the full node /api/graph's index no longer carries.
            qs = parse_qs(parsed.query or "")
            node_id = (qs.get("id", [None])[0] or "").strip()
            if not node_id:
                self._json({"error": "id parameter is required",
                            "agent": agent_name}, status=400)
            elif not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name})
            else:
                holder = {}

                def _node(snap):
                    node = viz_graph_data.get_node(snap, node_id)
                    holder["found"] = node is not None
                    return dict(node) if node is not None else {}

                resp = self._page(agent_name, _node, {})
                if not holder.get("found") and "unavailable" not in resp and "error" not in resp:
                    # Same body-less 404 shape as the catch-all route below
                    # (#2926's lesson): a keep-alive HTTP/1.1 client hangs on
                    # a body-less response with no Content-Length.
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self._json(resp)
        elif path == "/api/schema":
            # Schema is static (no DB required) — return the SSoT dict built
            # from engram_core / engram_query / engram_stats constants.
            self._json(viz_schema_data.get_schema_data())
        elif path == "/api/meta":
            meta_resp = {"agent": agent_name,
                         "snapshot": viz_agents.AGENTS.get(agent_name, {}).get("snapshot"),
                         "default_agent": viz_agents.DEFAULT_AGENT,
                         "label": viz_agents.AGENTS.get(agent_name, {}).get("label", agent_name)}
            # Include the own seat's memory-config (tier sizes, decay base) so the
            # front-end tier-classification uses the actual config values. For any
            # other seat the values are defaults and the payload says so.
            meta_resp["memory_config"] = viz_config_data._resolve_agent_config(agent_name)
            self._json(meta_resp)
        elif path == "/api/health":
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                self._json(self._page(agent_name, viz_health_data.get_health_data, {}))
        elif path == "/api/moments":
            # engram-alpha#3511: same agent resolution and unknown-agent convention
            # as /api/graph (200 + error body).
            if not known:
                self._json({"groups": [],
                            "error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name})
            else:
                self._json(self._page(agent_name, viz_moments_data.load_moments, {"groups": []}))
        elif path == "/api/stats":
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                self._json(self._page(agent_name, viz_stats_data.get_stats_data, {}))
        elif path == "/api/health/v2":
            # health-v2 SSoT panel (engram-alpha#2518). One agent only; only the own
            # seat has health snapshots this process may read.
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                resp = viz_health_v2_data.get_health_v2_data(agent_name)
                resp["agent"] = agent_name
                self._json(resp)
        elif path == "/api/health/v2/series":
            # health-v2 SERIES panel (engram-alpha#2575 PR C1). Always 200, even
            # for a fail-honest `{error, reason}` dict; an unknown agent is the
            # one case that still gets a real 404.
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                qs = parse_qs(parsed.query or "")
                version = (qs.get("version", [None])[0]) or None
                signal = (qs.get("signal", [None])[0]) or None
                resp = viz_health_v2_data.get_health_v2_series(agent_name, version, signal)
                resp["agent"] = agent_name
                self._json(resp)
        elif path == "/api/health/v2/live":
            # health-v2 score tile: the seat's last checkpoint score from its open snapshot,
            # labelled with the file's build time (viz opens no live store).
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                resp = viz_health_v2_data.get_health_v2_live_data(agent_name)
                resp["agent"] = agent_name
                self._json(resp)
        elif path == "/api/health/v2/model":
            # Curve Workbench (engram-alpha#2727) -- the SHIPPED scoring
            # model's curve/importance/aspect-points declarations. NOT
            # agent-scoped data (every seat on this install runs the SAME
            # code, so there is exactly one shipped model to read) --
            # unlike every other branch in this elif chain, this one does
            # not consult db_path/agent_name at all. Dev-tier-gated: 404
            # (not the fail-honest 200 the sibling `/series` endpoint
            # uses) when this build didn't ship the Workbench's data
            # module -- see _health_workbench_model_available()'s own
            # docstring. This endpoint stays on :5001 per engram-alpha#2754
            # PR B ("only the workbench PAGE and header LINK leave :5001")
            # even though the workbench PAGE itself has moved to its own
            # standalone entry point (viz.workbench, :5021 by default),
            # which serves its OWN unconditional copy of this same data.
            if not _health_workbench_model_available():
                self._json(
                    {"error": "Curve Workbench is not available in this "
                              "install (developer tier only)",
                     "reason": "not_developer_tier"},
                    status=404,
                )
            else:
                from .data import health_workbench as viz_health_workbench_data
                self._json(viz_health_workbench_data.get_workbench_model())
        elif path == "/api/calibration":
            if not known:
                self._json({"error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                self._json(self._page(agent_name, viz_calibration_data.get_calibration_data, {}))
        elif path == "/api/config":
            resp = viz_config_data.get_config_data(agent_name)
            self._json(resp)
        elif path == "/api/search":
            if not known:
                self._json({"results": [], "error": f"Unknown agent: {agent_name!r}",
                            "agent": agent_name}, status=404)
            else:
                qs = parse_qs(parsed.query or "")
                query = (qs.get("q", [None])[0] or "").strip()
                if not query:
                    self._json({"results": [], "error": "q parameter is required",
                                "agent": agent_name}, status=400)
                else:
                    self._json(self._page(
                        agent_name, lambda snap: viz_graph_data.search_nodes(snap, query),
                        {"results": []}))
        else:
            self.send_response(404)
            # Reviewer-fairy catch on PR-2926 (2026-09-14): an empty body with
            # no Content-Length was safe under the old HTTP/1.0 default-close
            # behavior (the closed connection itself signalled end-of-response)
            # but hangs a keep-alive HTTP/1.1 client indefinitely now that this
            # file sets protocol_version = "HTTP/1.1" -- reproduced live, a
            # real client's read timed out against this exact path pre-fix.
            # Content-Length: 0 is correct either way and costs nothing under
            # HTTP/1.0.
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_OPTIONS(self):
        """CORS preflight (engram-alpha#4441): answered only for this server's own origin
        (or a configured viz.allowed_origins entry); 403 for any other Origin; never a wildcard."""
        viz_cors.SameOriginGuard.handle_preflight(self)

    def do_PUT(self):
        """PUT /api/config/<key>?agent=<name>

        Request body: JSON {"value": <new_value>}
        Response (200 on success):
          {"ok": true, "restart_required": bool, "validated_value": <val>}
        Response (400 on validation error / unknown key):
          {"ok": false, "error": "<msg>"}
        Response (404 on path mismatch):
          {"ok": false, "error": "not found"}
        """
        # engram-alpha#4441: a PUT must prove same origin (X-Engram-Viz: 1, an Origin or Referer
        # of this server, Sec-Fetch-Site same-origin when sent) BEFORE the body is read or parsed.
        reason = self.put_refusal_reason()
        if reason is not None:
            viz_cors.send_refusal(self, 403, reason)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        # Route: /api/config/<key>  (key may be dotted, e.g. cadence.drowsiness_caution_pct)
        _PREFIX = "/api/config/"
        if not path.startswith(_PREFIX):
            self._json({"ok": False, "error": "not found"}, status=404)
            return

        key = path[len(_PREFIX):]
        if not key:
            self._json({"ok": False, "error": "key required in path"}, status=400)
            return

        # Parse request body.
        content_length = int(self.headers.get("Content-Length", 0) or 0)
        if content_length == 0:
            self._json({"ok": False, "error": "request body required"}, status=400)
            return
        try:
            body_bytes = self.rfile.read(content_length)
            body = json.loads(body_bytes)
        except (json.JSONDecodeError, ValueError) as exc:
            self._json({"ok": False, "error": f"invalid JSON body: {exc}"}, status=400)
            return

        if "value" not in body:
            self._json({"ok": False, "error": "'value' field required in body"}, status=400)
            return

        # Resolve agent — same as GET.
        agent_name, _known = viz_agents._resolve_agent(parsed.query)

        try:
            result = viz_config_data.write_config_key(agent_name, key, body["value"])
        except OSError:
            raise
        except Exception as exc:
            self._json(
                {"ok": False, "error": f"internal error: {exc}"}, status=500
            )
            return
        status = 200 if result.get("ok") else 400
        self._json(result, status=status)

    def _page(self, agent_name: str, reader, unavailable_base: dict) -> dict:
        """Open `agent_name`'s snapshot (every check, at this open), run `reader(snapshot)` and
        return its payload with the agent, the file's freshness and the page notes attached; or,
        when the seat is unavailable, `unavailable_base` plus the named reason: never an error
        page, never a silent skip."""
        with viz_agents.resolve_snapshot(agent_name) as res:
            if res.snapshot is None:
                resp = dict(unavailable_base)
                resp.update(error=res.unavailable, unavailable=res.reason, detail=res.detail,
                            notes=list(res.notes))
            else:
                try:
                    resp = reader(res.snapshot)
                except sqlite3.Error as exc:
                    # Backstop: a reader that lets a SQLite error out (a read it did not guard)
                    # still gives the page the ONE named state, never a 500 or SQLite's text.
                    resp = dict(unavailable_base)
                    resp.update(viz_snapshot_reader.unreadable_state(
                        res.snapshot, getattr(reader, "__name__", "page"), exc))
                resp.setdefault("snapshot", res.snapshot.freshness())
                resp["notes"] = list(res.notes)
        resp["agent"] = agent_name
        return resp

    def _json(self, data: dict, status: int = 200):
        """Send JSON response. status defaults to 200 (preserves the historical
        no-status callsite shape); pass an explicit status for error responses.

        If the client sends `Accept-Encoding: gzip`, the body is gzip-compressed
        and sent with `Content-Encoding: gzip` + the COMPRESSED Content-Length
        (engram-alpha#2866 fix 1 -- /api/graph ships uncompressed and can run to
        tens of MB on a large graph). A client that doesn't advertise gzip
        support gets byte-identical behavior to before this fix."""
        body = json.dumps(data, default=str).encode()
        accept_encoding = self.headers.get("Accept-Encoding", "")
        gzip_ok = "gzip" in accept_encoding
        if gzip_ok:
            body = gzip.compress(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if gzip_ok:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html: str):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _version_banner_lines(info: dict) -> list[str]:
    """Render the startup version report as stdout banner line(s).

    Follow-up to engram-alpha#2531: viz.server never configures Python
    logging (no basicConfig/handlers), so ``_VERSION_LOGGER.info(...)`` in
    ``_capture_and_log_version_info`` above is silently dropped by Python's
    last-resort handler (WARNING and above only) -- the server's real,
    always-visible startup output is this print() banner in main(), not the
    logger. Factored out of main() so the banner content is directly
    testable without spinning up argparse/HTTPServer.

    Always at least one line: "Loaded commit     ->  <sha or 'unknown
    (<reason>)'> on <branch or 'detached'>", with ", dirty" appended when
    dirty is truthy. A second "version warning: <warning>" line is added
    iff `info` carries a "warning" key. Never raises -- `info` is always
    one of capture_version_info()'s own shapes."""
    sha = info.get("sha")
    sha_display = sha if sha is not None else f"unknown ({info.get('reason', 'unknown reason')})"
    branch = info.get("branch")
    branch_display = branch if branch is not None else "detached"
    dirty_suffix = ", dirty" if info.get("dirty") else ""

    lines = [f"Loaded commit     →  {sha_display} on {branch_display}{dirty_suffix}"]
    if "warning" in info:
        lines.append(f"⚠ version warning: {info['warning']}")
    return lines


def main():
    parser = argparse.ArgumentParser(
        description="ENGRAM visualization server — D3 force-directed graph of published snapshots"
    )
    parser.add_argument("--port", type=int, default=viz_agents.DEFAULT_PORT,
                        help=f"Port to listen on (default: {viz_agents.DEFAULT_PORT})")
    parser.add_argument("--snapshot-root", default=None,
                        help="The directory of published snapshots: every immediate "
                             "subdirectory is a seat, read from <root>/<name>/latest.db. The "
                             "root must be a real directory owned by root or by the user viz "
                             "runs as, writable by no one else.")
    parser.add_argument("--db", default=None,
                        help="REFUSED (any value): viz opens no live store. Use "
                             "--snapshot-root.")
    parser.add_argument("--config", default=None,
                        help="Optional config JSON: override labels/default/exclude for the "
                             "seats of the snapshot root (a 'db' key is refused). Without "
                             "--no-autodetect, the root's seats are always the base.")
    parser.add_argument("--bind", default="127.0.0.1",
                        help="Address to bind to (default: 127.0.0.1)")
    parser.add_argument("--no-autodetect", action="store_true",
                        help="Do not list the root: use only the seats --config names.")
    parser.add_argument("--access-log", default=None,
                        help="Optional path to an access-log file. When set, appends "
                             "one line per request (ISO-UTC method path status "
                             "duration_ms remote). Default: off (no access logging, "
                             "unchanged behavior).")
    args = parser.parse_args()

    if args.access_log:
        global _ACCESS_LOG_PATH
        _ACCESS_LOG_PATH = os.path.expanduser(args.access_log)

    if args.db:
        parser.error(viz_agents.DB_REFUSAL)

    # engram-alpha#4441: the configured viz.allowed_origins, read ONCE from this process's own
    # config (never from an ?agent= agent's), feeding both the Origin and the Host check.
    viz_cors.load_configured_origins()

    # Resolves AGENTS/DEFAULT_AGENT/_AGENT_STARTUP_MODE/_AGENT_STARTUP_CONFIG/
    # _AGENT_CACHE_TS from these same --db/--config/--no-autodetect flags.
    # Extracted to viz.agents (engram-alpha#2754 PR B) so viz.workbench's
    # own main() resolves the IDENTICAL agent set from the same flags --
    # see that function's own docstring for the full account of why this
    # moved and the hazard it's careful about (module-attribute reassignment,
    # not a local `global`).
    try:
        viz_agents.configure_agents_from_args(args)
    except ValueError as exc:
        parser.error(str(exc))

    # ThreadingHTTPServer (engram-alpha#2866 fix 2): plain HTTPServer is
    # single-threaded, so one slow client blocks every other request behind
    # it (measured: a 193-byte request delayed 58s behind a rate-limited
    # competitor). One thread per connection removes that head-of-line
    # block. Combined with Handler.protocol_version = "HTTP/1.1" above for
    # keep-alive.
    ThreadingHTTPServer.allow_reuse_address = True
    bind = args.bind or "127.0.0.1"
    server = ThreadingHTTPServer((bind, args.port), Handler)
    for line in _version_banner_lines(_VERSION_INFO):
        print(line)
    print(f"ENGRAM Visualizer →  http://localhost:{args.port}")
    print(f"Health Dashboard  →  http://localhost:{args.port}/health")
    print(f"Config tab        →  http://localhost:{args.port}/config")
    print("Agents registered:")
    for name, info in viz_agents.AGENTS.items():
        marker = " (default)" if name == viz_agents.DEFAULT_AGENT else ""
        where = info.get("snapshot") or "own view only"
        print(f"   - {name}{marker}: {where}")
    print("Press Ctrl-C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
