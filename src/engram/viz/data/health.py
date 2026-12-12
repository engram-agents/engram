"""viz.data.health — the (v1) live health-metrics data assembly for
/api/health (engram-alpha#2555 PR A, pure relocation of viz_server.py's
``get_health_data``, byte-identical function body).

v1 only -- the health-v2 SSoT panel (engram-alpha#2518) lands as a NEW
module beside this one once #2555 merges, per the design's own
sequencing note ("health.py (v1; the health-v2 panel lands beside it --
#2518)").

No HTTP, no HTML -- unit-testable in isolation.
"""

from __future__ import annotations

import math
import re
import sqlite3

from . import snapshot_reader as _sr

# A label of the file (a node type, a relation, a day, an action) is printable ASCII with none of
# `<`, `>`, `&`, a quote or `=`: the page escapes it again, but a file's text never reaches the
# payload as markup (engram#5100 slice 4). Same set as `stats._UNSAFE_REASON_CHARS`.
_LABEL_MAX = 80
_UNSAFE_LABEL_CHARS = re.compile(r"[^A-Za-z0-9_ .,:()/-]")


def _num(v):
    """A number the page may show: an int or a finite float, else None. A bool, text, bytes, NaN
    and an infinity are None, so a published file's text in a numeric column never reaches the
    payload as text (the page puts numbers into HTML). Same rule as `stats._num`."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _label(v):
    """A label out of the file as text safe to carry: printable ASCII, no HTML metacharacter, at
    most `_LABEL_MAX` characters. A NULL stays the key `null` it was always sent as."""
    if v is None:
        return "null"
    if isinstance(v, bytes):
        v = v.decode("ascii", "replace")
    return _UNSAFE_LABEL_CHARS.sub("?", str(v))[:_LABEL_MAX]


def get_sql_backup_capability() -> dict:
    """Return the dashboard interpreter's real SQL-backup capability.

    This is intentionally a fresh probe for each explicit health request: a
    selected agent's graph or a remote backup worker cannot establish the
    dashboard process's capability.
    """
    try:
        from engram_backup import probe_sql_backup_capability
        return probe_sql_backup_capability()
    except Exception as exc:
        return {
            "available": False,
            "error": "%s: %s" % (type(exc).__name__, exc),
            "backend_sqlite_version": None,
            "python_version": None,
            "interpreter": None,
            "iterator_kind": None,
        }


def get_health_data(snapshot) -> dict:
    """Health metrics + trend from an open snapshot (`viz.data.snapshot_reader.Snapshot`).

    The three views answer the same keys: counts by type and relation, the confidence
    distribution, tainted / stale / retracted / orphans, resolution rates, the edit counts by
    day and the health trend. Where a view does not carry a number the key is None, never a
    made-up value (the full view carries no embedding presence, so `embedding_pct` is None
    there); the one place a missing number is shown as 0 is the `health_trend` list, whose
    points carry 0 for a score or a total the file does not hold, as the base page did. `current_turn` and the health score come from the file's own `health_trend` (the
    seat's config.json and health-snapshots directory are not read: they are not in a snapshot).
    """
    backup_capability = get_sql_backup_capability()
    conn = snapshot.conn
    conn.row_factory = sqlite3.Row
    narrow = snapshot.view == "narrow"
    nid = "sid" if narrow else "id"
    try:
        data: dict = {"backup_capability": backup_capability, "snapshot": snapshot.freshness()}

        type_rows = conn.execute(
            """SELECT type, COUNT(*) as total, SUM(is_current) as current_count
               FROM nodes GROUP BY type"""
        ).fetchall()
        type_counts = {}
        total_nodes = 0
        total_current = 0
        for r in type_rows:
            # two types that read the same once cleaned are one key holding both counts
            kept = type_counts.setdefault(_label(r["type"]), {"total": 0, "current": 0})
            kept["total"] += r["total"]
            kept["current"] += r["current_count"]
            total_nodes += r["total"]
            total_current += r["current_count"]
        data["node_counts"] = type_counts
        data["total_nodes"] = total_nodes
        data["total_current"] = total_current

        edge_rows = conn.execute(
            "SELECT relation, COUNT(*) as c FROM edges GROUP BY relation"
        ).fetchall()
        edge_counts: dict = {}
        for r in edge_rows:
            key = _label(r["relation"])
            edge_counts[key] = edge_counts.get(key, 0) + r["c"]
        data["edge_counts"] = edge_counts
        data["total_edges"] = sum(r["c"] for r in edge_rows)

        conf_buckets = {"0.0-0.2": 0, "0.2-0.4": 0, "0.4-0.6": 0,
                        "0.6-0.8": 0, "0.8-1.0": 0}
        for cr in conn.execute(
            "SELECT confidence FROM nodes WHERE is_current = 1 AND confidence IS NOT NULL"
        ).fetchall():
            c = _num(cr["confidence"])
            if c is None:  # a text value in the column is no confidence: skipped, not a failure
                continue
            if c < 0.2: conf_buckets["0.0-0.2"] += 1
            elif c < 0.4: conf_buckets["0.2-0.4"] += 1
            elif c < 0.6: conf_buckets["0.4-0.6"] += 1
            elif c < 0.8: conf_buckets["0.6-0.8"] += 1
            else: conf_buckets["0.8-1.0"] += 1
        data["confidence_distribution"] = conf_buckets

        # Pending cascade markers by operation (#2013/#2009). The narrow file carries only the
        # pending ones, keyed by the build's surrogate id.
        marker_node = "node_sid" if narrow else "node_id"
        pending = "" if narrow else "AND cm.status = 'pending' "
        for key, op in (("tainted", "retract"), ("stale", "supersede")):
            data[key] = conn.execute(
                f"SELECT COUNT(DISTINCT cm.{marker_node}) as c FROM cascade_markers cm "
                f"JOIN nodes n ON n.{nid} = cm.{marker_node} "
                f"WHERE n.is_current = 1 {pending}AND cm.root_op = ?", (op,)
            ).fetchone()["c"]
        data["retracted"] = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE status = 'retracted'"
        ).fetchone()["c"]
        src, dst = ("source_sid", "target_sid") if narrow else ("source_id", "target_id")
        data["orphans"] = conn.execute(f"""
            SELECT COUNT(*) as c FROM nodes n WHERE n.is_current = 1
              AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.{src} = n.{nid})
              AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.{dst} = n.{nid})
        """).fetchone()["c"]

        if snapshot.view == "full":
            data["embedding_pct"] = None  # the shared full view carries no embedding presence
        else:
            with_emb = conn.execute(
                "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1 AND has_embedding = 1"
            ).fetchone()["c"]
            data["embedding_pct"] = (round(with_emb / total_current * 100, 1)
                                     if total_current else 0)

        data["feeling_reports"] = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE type = 'feeling_report' AND is_current = 1"
        ).fetchone()["c"]

        for ntype, label in [("question", "questions"), ("conjecture", "conjectures")]:
            total = conn.execute("SELECT COUNT(*) as c FROM nodes WHERE type = ?", (ntype,)).fetchone()["c"]
            resolved = conn.execute(
                "SELECT COUNT(*) as c FROM nodes WHERE type = ? AND status NOT IN ('open', 'active')",
                (ntype,)
            ).fetchone()["c"]
            data[f"{label}_total"] = total
            data[f"{label}_resolved"] = resolved

        edit_by_day: dict = {}
        for r in conn.execute("SELECT day, action, count FROM edit_counts ORDER BY day"):
            if r["day"] is None:
                continue
            day, action = _label(r["day"]), _label(r["action"])
            acts = edit_by_day.setdefault(day, {})
            n = _num(r["count"])
            acts[action] = n if acts.get(action) is None else acts[action] + (n or 0)
        data["edit_by_day"] = edit_by_day

        trend = []
        rows = conn.execute(
            "SELECT turn, timestamp, health_score, total_current FROM health_trend "
            "ORDER BY timestamp, turn").fetchall()
        for s in rows:
            score, total = _num(s["health_score"]), _num(s["total_current"])
            trend.append({"turn": _num(s["turn"]), "timestamp": s["timestamp"],
                          "health_score": score if score is not None else 0,
                          "total_nodes": total if total is not None else 0})
        data["health_trend"] = trend
        data["current_turn"] = _num(rows[-1]["turn"]) if rows else 0

        # The score is the last checkpoint's, as the file's trend carries it: never recomputed.
        # A score that is not a number is no score (the page then says "unavailable").
        if rows and _num(rows[-1]["health_score"]) is not None:
            last = rows[-1]
            data["health_score"] = _num(last["health_score"])
            data["health_score_error"] = None
            data["health_score_detail"] = {
                "points_in_play": None, "unscored_aspects": None, "composed_coverage": None,
                "snapshot_id": None, "checkpoint_mode": None,
                "written_at": last["timestamp"], "turn": _num(last["turn"]),
                "source": "the last row of health_trend in the snapshot",
            }
        else:
            data["health_score"] = None
            data["health_score_error"] = ("health_score unavailable: the snapshot's "
                                          "health_trend has no scored row")
            data["health_score_detail"] = {"error": "no scored row in health_trend"}

        return data

    except sqlite3.Error as e:
        return {**_sr.unreadable_state(snapshot, "health", e),
                "backup_capability": backup_capability}
    except Exception as e:
        return {"error": str(e), "backup_capability": backup_capability}
